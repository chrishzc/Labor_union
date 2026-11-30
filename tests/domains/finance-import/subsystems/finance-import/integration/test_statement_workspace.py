"""Observable archive validation, download safety and display-only warning rules."""
from io import BytesIO

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest


@pytest.mark.parametrize("scheme,recipient", [("split", "staff"), ("advance", "client")])
def test_subsidy_payment_estimate_and_formal_precedence(scheme, recipient):
    from datetime import date
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import SubsidyPayment, _subsidy_payments
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem, StaffFundingPortion

    service_end = date(2026, 11, 12)
    assert _subsidy_payments(scheme, 0, service_end, "測試客戶", (), ()) == ()
    assert _subsidy_payments(scheme, 3200, service_end, "測試客戶", (), ()) == (
        SubsidyPayment(recipient, "測試客戶" if recipient == "client" else "", 3200, "2027-01-15", "estimate"),
    )

    client_items = staff_items = ()
    if recipient == "client":
        client_items = (ClientAccountingItem(
            "refund", "payable", "補助退款", "測試客戶", 1800, 0, False, "1",
            "2027-02-15", obligation_type="subsidy_return",
        ),)
    else:
        staff_items = (StaffAccountingItem(
            "payout", "payable", "月嫂服務費", "測試月嫂", 2400, 0, False, "1", "2026-12-15",
            funding_portions=(StaffFundingPortion("subsidy", 1800, date(2027, 2, 15), 0, 1800),),
        ),)
    assert _subsidy_payments(scheme, 3200, service_end, "測試客戶", client_items, staff_items) == (
        SubsidyPayment(recipient, "測試客戶" if recipient == "client" else "測試月嫂", 1800, "2027-02-15", "formal"),
    )


@pytest.mark.parametrize('suffix,memo', [
    ('115032', '  ＨＣ１１５０３２服務人員薪資\n'),
    ('115093', 'ＨＣ１１５０９３雇主補助款'),
])
def test_case_original_bank_memos_use_unique_canonical_case_without_payment(suffix, memo):
    from infrastructure.mysql.accounting_workspace_repository import query_case_bank_memos
    case = '115000' + suffix[-3:]

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params):
            assert sql.startswith('SELECT') and 'FOR UPDATE' not in sql
            if 'SELECT DISTINCT virtual_account' in sql:
                self.rows = [{'virtual_account': '99781699' + suffix}]
            elif 'FROM finance_import_rows' in sql:
                assert "format_id='taishin' AND direction='outgoing'" in sql
                self.rows = [
                    {'id':1,'transaction_date':'2026-11-09','memo':memo},
                    {'id':2,'transaction_date':'2026-11-09','memo':'HC115999其他案件'},
                    {'id':3,'transaction_date':'2026-11-09','memo':memo+' HC115999'},
                    {'id':4,'transaction_date':'2026-11-09','memo':'1234567890123456789'},
                ]
            else:
                assert 'client_legacy_virtual_accounts' in sql
                self.rows = [{'case_no':case}]
        def fetchall(self): return self.rows

    class Connection:
        def cursor(self): return Cursor()

    [note] = query_case_bank_memos(Connection(), case)
    assert note.memo == memo
    assert note.identity == 'finance-import-row:1'


def test_subsidy_evidence_batch_matches_single_case_results_and_keeps_cross_case_ownership():
    from infrastructure.mysql.accounting_workspace_repository import (
        query_reconciled_subsidy_evidence,
        query_reconciled_subsidy_evidence_batch,
    )

    cases = ('CASE-A', 'CASE-B')
    ledger = [
        {'case_no':'CASE-A','id':1,'amount_ntd':100,'finance_import_row_id':77,'entry_type':'receipt',
         'reversal_id':None,'reversed_ntd':None,'format_id':'taishin','direction':'incoming'},
        {'case_no':'CASE-A','id':4,'amount_ntd':50,'finance_import_row_id':None,'entry_type':'receipt',
         'reversal_id':5,'reversed_ntd':20,'format_id':None,'direction':None},
        {'case_no':'CASE-B','id':3,'amount_ntd':200,'finance_import_row_id':None,'entry_type':'receipt',
         'reversal_id':None,'reversed_ntd':None,'format_id':None,'direction':None},
        {'case_no':'CASE-B','id':6,'amount_ntd':40,'finance_import_row_id':88,'entry_type':'subsidy_return',
         'reversal_id':None,'reversed_ntd':None,'format_id':'taishin','direction':'outgoing'},
    ]
    proof_owners = [{'row_id':77,'case_no':'CASE-B'}]
    allocation_owners = [
        {'ledger_entry_id':1,'case_no':'CASE-B'},
        {'ledger_entry_id':3,'case_no':'CASE-B'},
        {'ledger_entry_id':4,'case_no':'CASE-A'},
    ]

    class Cursor:
        def __init__(self):
            self.rows = []
            self.one = None
            self.calls = 0
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params=()):
            self.calls += 1
            self.rows = []
            self.one = None
            if 'e.case_no IN' in sql:
                self.rows = ledger
            elif 'SELECT e.id,e.amount_ntd' in sql:
                self.rows = [row for row in ledger if row['case_no'] == params[0]]
            elif 'SELECT DISTINCT o.case_no,e.id' in sql or 'SELECT DISTINCT e.id' in sql:
                self.rows = []
            elif 'SELECT m.case_no,e.id' in sql:
                self.rows = []
            elif 'SELECT e.id FROM government_subsidy_period_members' in sql:
                self.one = None
            elif 'SELECT i.case_no FROM government_subsidy_transactions' in sql:
                self.rows = [{'case_no':'CASE-B'}]
            elif 'SELECT i.id FROM government_subsidy_transactions' in sql:
                self.one = {'id':1} if params[0] == 'CASE-B' else None
            elif 'SELECT row_id' in sql and 'FROM (' in sql:
                ids = set(params[:-1]) if 'case_no<>%s' in sql else set(params)
                excluded_case = params[-1] if 'case_no<>%s' in sql else None
                self.rows = [
                    row for row in proof_owners
                    if row['row_id'] in ids and row['case_no'] != excluded_case
                ]
            elif 'SELECT a.ledger_entry_id,o.case_no' in sql:
                self.rows = allocation_owners
            elif 'SELECT o.case_no FROM client_ledger_obligation_allocations' in sql:
                self.rows = [
                    {'case_no':row['case_no']} for row in allocation_owners
                    if row['ledger_entry_id'] in params[:-1] and row['case_no'] != params[-1]
                ]
            else:
                raise AssertionError(f'unexpected SQL: {sql}')
        def fetchall(self): return self.rows
        def fetchone(self): return self.one if self.one is not None else (self.rows[0] if self.rows else None)

    class Connection:
        def __init__(self): self.cursors = []
        def cursor(self):
            cursor = Cursor()
            self.cursors.append(cursor)
            return cursor

    connection = Connection()
    batch = query_reconciled_subsidy_evidence_batch(connection, list(cases))
    assert len(connection.cursors) == 1 and connection.cursors[0].calls == 6
    assert len(batch) == 2
    assert batch['CASE-A'].receipts == (('client:1', 100), ('client:4', 30))
    assert batch['CASE-A'].ambiguous is True  # full receipt evidence belongs to CASE-B
    assert batch['CASE-B'].receipts == (('client:3', 200),)
    assert batch['CASE-B'].customer_refunds == ('bank:88',)
    assert batch['CASE-B'].government_received is True
    assert batch['CASE-B'].ambiguous is False
    assert batch == {
        case: query_reconciled_subsidy_evidence(connection, case)
        for case in cases
    }


def test_subsidy_evidence_batch_returns_empty_evidence_and_propagates_query_errors():
    from infrastructure.mysql.accounting_workspace_repository import query_reconciled_subsidy_evidence_batch
    from domains.finance_import.statement_archive import ReconciledSubsidyEvidence

    class Cursor:
        def __init__(self): self.calls = 0
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params=()):
            self.calls += 1
            if 'SELECT i.case_no FROM government_subsidy_transactions' in sql:
                self.rows = []
            else:
                self.rows = []
        def fetchall(self): return self.rows

    class Connection:
        def __init__(self): self.cursors = []
        def cursor(self):
            cursor = Cursor()
            self.cursors.append(cursor)
            return cursor

    empty = ReconciledSubsidyEvidence((), (), (), False, False)
    connection = Connection()
    cases = [f'CASE-EMPTY-{index}' for index in range(101)]
    result = query_reconciled_subsidy_evidence_batch(connection, cases)
    assert result == {case:empty for case in cases}
    assert len(connection.cursors) == 2
    assert [cursor.calls for cursor in connection.cursors] == [4, 4]

    class FailingCursor(Cursor):
        def execute(self, _sql, _params=()): raise RuntimeError('query_failed')
    class FailingConnection:
        def cursor(self): return FailingCursor()
    with pytest.raises(RuntimeError, match='query_failed'):
        query_reconciled_subsidy_evidence_batch(FailingConnection(), ['CASE-FAIL'])

    class OwnerQueryFailingCursor(Cursor):
        def execute(self, sql, _params=()):
            if 'e.case_no IN' in sql:
                self.rows = [{'case_no':'CASE-FAIL','id':1,'amount_ntd':1,
                              'finance_import_row_id':8,'entry_type':'receipt',
                              'reversal_id':None,'reversed_ntd':None,
                              'format_id':'taishin','direction':'incoming'}]
            elif 'SELECT row_id,case_no FROM (' in sql:
                raise RuntimeError('owner_query_failed')
            else:
                self.rows = []
    class OwnerQueryFailingConnection:
        def cursor(self): return OwnerQueryFailingCursor()
    with pytest.raises(RuntimeError, match='owner_query_failed'):
        query_reconciled_subsidy_evidence_batch(OwnerQueryFailingConnection(), ['CASE-FAIL'])


@pytest.mark.parametrize('foreign_bank,foreign_allocation,ambiguous', [
    (False, False, False),
    (True, False, True),
    (False, True, True),
], ids=['same-case', 'foreign-bank-only', 'foreign-allocation-only'])
def test_subsidy_evidence_batch_chunks_derived_ids_without_losing_cross_case_owners(
    foreign_bank, foreign_allocation, ambiguous,
):
    from infrastructure.mysql.accounting_workspace_repository import (
        SUBSIDY_EVIDENCE_ID_QUERY_LIMIT,
        query_reconciled_subsidy_evidence_batch,
    )

    count = SUBSIDY_EVIDENCE_ID_QUERY_LIMIT + 1
    ledger = [
        {'case_no':'CASE-A','id':identity,'amount_ntd':1,'finance_import_row_id':identity,
         'entry_type':'receipt','reversal_id':None,'reversed_ntd':None,
         'format_id':'taishin','direction':'incoming'}
        for identity in range(1, count + 1)
    ]
    queries = []
    executions = []

    class Cursor:
        def __init__(self): self.rows = []
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params=()):
            executions.append((sql, tuple(params)))
            queries.append((sql, tuple(params)))
            if 'e.case_no IN' in sql: self.rows = ledger
            elif 'SELECT DISTINCT o.case_no,e.id' in sql: self.rows = []
            elif 'SELECT m.case_no,e.id' in sql: self.rows = []
            elif 'SELECT i.case_no FROM government_subsidy_transactions' in sql: self.rows = []
            elif 'SELECT row_id,case_no FROM (' in sql:
                ids = set(params)
                owner = 'CASE-OTHER' if foreign_bank else 'CASE-A'
                self.rows = [{'row_id':count,'case_no':owner}] if count in ids else []
            elif 'SELECT a.ledger_entry_id,o.case_no' in sql:
                ids = set(params)
                owner = 'CASE-OTHER' if foreign_allocation else 'CASE-A'
                self.rows = [{'ledger_entry_id':count,'case_no':owner}] if count in ids else []
            else: raise AssertionError(f'unexpected SQL: {sql}')
        def fetchall(self): return self.rows

    class Connection:
        def cursor(self): return Cursor()

    result = query_reconciled_subsidy_evidence_batch(Connection(), ['CASE-A'])
    assert len(result['CASE-A'].receipts) == count
    assert result['CASE-A'].ambiguous is ambiguous
    assert len(executions) == 8
    owner_queries = [
        params for sql, params in queries
        if 'SELECT row_id,case_no FROM (' in sql or 'SELECT a.ledger_entry_id,o.case_no' in sql
    ]
    bank_queries = [params for sql, params in queries if 'SELECT row_id,case_no FROM (' in sql]
    allocation_queries = [params for sql, params in queries if 'SELECT a.ledger_entry_id,o.case_no' in sql]
    assert [len(params) for params in bank_queries] == [1000, 1]
    assert [len(params) for params in allocation_queries] == [1000, 1]
    assert all(0 < len(params) <= SUBSIDY_EVIDENCE_ID_QUERY_LIMIT for params in owner_queries)


def test_saved_subsidy_plan_and_arrangement_batch_matches_single_case_state():
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState

    plans = [
        {'case_no':'CASE-A','version':2,'scheme':'direct','actor':'admin:2',
         'operation_key':'manual-two','created_epoch':100},
        {'case_no':'CASE-A','version':1,'scheme':'split','actor':'admin:1',
         'operation_key':'bank-subsidy:17:digest','created_epoch':200},
    ]
    arrangements = [
        {'case_no':'CASE-A','version':2,'action':'confirm_direct','reason':'最新依據','actor':'admin:2',
         'created_epoch':100},
        {'case_no':'CASE-A','version':1,'action':'revoke_direct','reason':'舊依據','actor':'admin:1',
         'created_epoch':200},
    ]

    class Cursor:
        def __init__(self):
            self.rows = []
            self.calls = []
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params):
            self.calls.append((sql, params))
            cases = set(params if 'case_no IN' in sql else (params[0],))
            rows = plans if 'finance_case_subsidy_plan_events' in sql else arrangements
            self.rows = sorted(
                (row for row in rows if row['case_no'] in cases),
                key=lambda row: (row['case_no'], row['version']) if 'case_no IN' in sql else row['version'],
            )
        def fetchall(self): return self.rows

    class Connection:
        def __init__(self): self.cursor_instance = Cursor()
        def cursor(self): return self.cursor_instance

    connection = Connection()
    state = MySqlAccountingWorkspaceState(connection)
    cases = ('CASE-A', 'CASE-B')
    batch = state.subsidy_plans_and_arrangements_batch(cases)

    assert tuple(batch) == cases
    assert batch == {
        case_no: (state.subsidy_plan(case_no), state.arrangement(case_no))
        for case_no in cases
    }
    plan, arrangement = batch['CASE-A']
    assert plan.selected_scheme == 'direct'
    assert plan.confirmation_source == 'manual'
    assert plan.events[0].bank_row_identity == 'finance-import-row:17'
    assert arrangement.direct_confirmed is True
    assert arrangement.events[-1].reason == '最新依據'
    assert batch['CASE-B'][0].version == batch['CASE-B'][1].version == 0
    assert batch['CASE-B'][0].events == batch['CASE-B'][1].events == ()
    batch_reads = connection.cursor_instance.calls[:2]
    assert all('ORDER BY case_no,version' in sql and 'FOR UPDATE' not in sql for sql, _ in batch_reads)


def test_saved_subsidy_plan_and_arrangement_batch_chunks_at_one_hundred_cases():
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState

    calls = []

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params): calls.append((sql, params))
        def fetchall(self): return []

    class Connection:
        def cursor(self): return Cursor()

    cases = tuple(f'CASE-{index:03}' for index in range(101))
    result = MySqlAccountingWorkspaceState(Connection()).subsidy_plans_and_arrangements_batch(cases)

    assert tuple(result) == cases
    assert [len(params) for _sql, params in calls] == [100, 100, 1, 1]
    assert all('ORDER BY case_no,version' in sql for sql, _ in calls)


def test_case_get_preserves_original_memos_as_strict_typed_list():
    from types import SimpleNamespace
    from subsystems.finance_import.accounting_workspace import CaseAccounting, CaseBankMemo
    case = CaseAccounting('115000032','Synthetic',None,None,None,None,0,(),(),(),(),
        bank_memos=(CaseBankMemo('finance-import-row:1','2026-11-09','ＨＣ１１５０３２服務人員薪資'),))
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_accounting_workspace] = lambda: SimpleNamespace(query=lambda _: case)
    with TestClient(app) as client:
        response = client.get('/cases/115000032/accounting')
    assert response.status_code == 200
    assert response.json()['data']['bank_memos'] == [
        {'identity':'finance-import-row:1','occurred_on':'2026-11-09','memo':'ＨＣ１１５０３２服務人員薪資'},
    ]

from api.dependencies.admin_auth import require_admin


def test_historical_collection_progress_uses_existing_periods_without_inventing_zero_stages():
    from domains.finance_import.statement_archive import CollectionStageSource, current_collection_progress
    original = CollectionStageSource('first',72000,72000,'2025-02-15')
    assert not current_collection_progress((original,)).sources_complete
    complete = current_collection_progress((original,),historical=True)
    assert complete.sources_complete and complete.stage=='scheme'
    partial = current_collection_progress((CollectionStageSource('first',72000,70000,'2025-02-15'),),historical=True)
    assert partial.stage=='first' and partial.remaining_ntd==2000
    assert not current_collection_progress((),historical=True).sources_complete
from api.dependencies.finance_import import get_accounting_workspace, get_statement_archive_application
from api.routes.finance_statement_workspace import router
from domains.finance_import.statement_archive import accounting_warning, bank_import_type
from subsystems.finance_import.statement_archive import StatementExportRow


def test_accounting_workspace_completion_requires_the_saved_plan_evidence_to_remain_valid():
    from domains.finance_import.statement_archive import (
        CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent,
    )
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace, CaseAccounting

    class State:
        def case_client(self, case_no: str) -> str:
            return 'Synthetic'

        def dismissed(self, case_no: str, *, for_update: bool = False) -> dict[tuple[str, str, int], tuple[str, str]]:
            return {}

    stages = tuple(
        ClientAccountingItem(
            stage, 'receivable', stage, 'Synthetic', amount, amount, True, 'v1', '2026-11-01',
            payment_stage=stage,
        )
        for stage, amount in (('deposit', 20), ('first', 40), ('second', 40))
    )
    evidence = ReconciledSubsidyEvidence(receipts=(('client:1', 60),))

    def project(plan: CaseSubsidyPlan) -> CaseAccounting:
        workspace = AccountingWorkspace(
            State(), lambda *_args, **_kwargs: (stages, ()),
            lambda *_args, **_kwargs: ((), ()), subsidy=lambda _: 40,
            plan=lambda _: plan, case_total=lambda _: 100,
            subsidy_evidence=lambda *_args, **_kwargs: evidence,
        )
        return workspace.query('CASE')

    confirmed = project(CaseSubsidyPlan('CASE', 1, (SubsidyPlanEvent(
        1, 'split', 'admin', '2026-11-01', 'receipt', receipt_identity='client:1',
    ),)))
    unsupported = project(CaseSubsidyPlan('CASE', 1, (SubsidyPlanEvent(
        1, 'split', 'admin', '2026-11-01', 'receipt', receipt_identity='client:2',
    ),)))

    assert confirmed.customer_fully_received is True
    assert confirmed.collection_progress.stage == 'scheme'
    assert confirmed.scheme == 'split' and confirmed.ongoing_completed is True
    assert unsupported.customer_fully_received is True
    assert unsupported.collection_progress.stage == 'scheme'
    assert unsupported.scheme == 'unknown' and unsupported.scheme_conflict is True
    assert unsupported.ongoing_completed is False


def test_historical_completion_counts_open_customer_refund_recovery_after_complete_stages():
    from decimal import Decimal
    from domains.finance_import.statement_archive import CaseSubsidyPlan, SubsidyPlanEvent
    from subsystems.client_finance.case_accounting_query import (
        ClientAccountingItem, ClientCaseFunding, ClientCasePaymentTerms,
    )
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace

    class State:
        def case_client(self, case_no: str) -> str:
            return 'Synthetic'

        def dismissed(self, case_no: str, *, for_update: bool = False) -> dict[tuple[str, str, int], tuple[str, str]]:
            return {}

    stages = tuple(
        ClientAccountingItem(
            stage, 'receivable', stage, 'Synthetic', amount, amount, True, 'v1', '2026-11-01',
            payment_stage=stage,
        )
        for stage, amount in (('deposit', 20), ('first', 40), ('second', 40))
    )
    funding = ClientCaseFunding('CASE', '一般市民', Decimal(80), Decimal(50), 100)
    terms = ClientCasePaymentTerms(funding=funding, historical_stages=True)
    plan = CaseSubsidyPlan('CASE', 1, (SubsidyPlanEvent(
        1, 'split', 'admin', '2026-11-01T00:00:00+00:00', source='manual',
    ),))

    def project_recovery(actual_ntd: int):
        recovery = ClientAccountingItem(
            'client-over-refund-recovery:1', 'receivable', '客戶退款超付追償', 'Synthetic',
            200, actual_ntd, actual_ntd > 0, 'v1', '2026-11-01',
            obligation_type='over_refund_recovery',
        )
        items = (*stages, recovery)
        return AccountingWorkspace(
            State(), lambda *_args, **_kwargs: (items, ()), lambda *_args, **_kwargs: ((), ()),
            subsidy=lambda _: 40, payment_terms=lambda _: terms, plan=lambda _: plan,
        ).query('CASE')

    open_recovery = project_recovery(150)
    closed_recovery = project_recovery(200)

    assert all(item.expected_ntd == item.actual_ntd for item in stages)
    assert open_recovery.client_items[:-1] == closed_recovery.client_items[:-1] == stages
    assert (open_recovery.customer_amount_ntd, open_recovery.customer_paid_ntd) == (300, 250)
    assert (closed_recovery.customer_amount_ntd, closed_recovery.customer_paid_ntd) == (300, 300)
    assert open_recovery.client_items[-1].remaining_ntd == 50
    assert closed_recovery.client_items[-1].remaining_ntd == 0
    assert open_recovery.scheme == closed_recovery.scheme == 'split'
    assert not open_recovery.scheme_conflict and not closed_recovery.scheme_conflict
    assert not open_recovery.full_subsidy and not closed_recovery.full_subsidy
    assert open_recovery.collection_progress == closed_recovery.collection_progress
    assert open_recovery.collection_progress.stage == 'scheme'
    assert open_recovery.collection_progress.sources_complete is True
    assert open_recovery.customer_fully_received is False
    assert closed_recovery.customer_fully_received is True
    assert open_recovery.ongoing_completed is False
    assert closed_recovery.ongoing_completed is True


def test_batched_client_receivables_keep_historical_recovery_in_ongoing_membership():
    from domains.finance_import.statement_archive import accounting_workspace_ongoing_completed
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting_receivable_items_batch
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem

    cases = ("CASE-OPEN", "CASE-CLOSED")
    obligations = [
        {
            "case_no": case_no,
            "obligation_identity": f"{stage}:{case_no}",
            "obligation_type": stage,
            "direction": "receivable_from_client",
            "due_date": "2026-11-01",
            "status": "open",
            "amount_due_ntd": amount,
            "projection_version": 1,
            "after_amount_ntd": amount,
            "source_event_identity": f"source:{stage}:{case_no}",
            "account_version": 1,
            "client_name": "Synthetic",
            "confirmation_kind": None,
            "amount_snapshot_ntd": None,
            "historical_event": None,
            "historical_payment_date": None,
            "recognized_ntd": 0,
        }
        for case_no in cases
        for stage, amount in (("deposit", 20), ("first", 40), ("second", 40))
    ]
    obligations.extend(
        {
            "case_no": case_no,
            "obligation_identity": f"adjustment:{case_no}",
            "obligation_type": "adjustment",
            "direction": "receivable_from_client",
            "due_date": "2026-11-01",
            "status": "settled",
            "amount_due_ntd": 0,
            "projection_version": 1,
            "after_amount_ntd": 30,
            "source_event_identity": f"source:adjustment:{case_no}",
            "account_version": 1,
            "client_name": "Synthetic",
            "confirmation_kind": None,
            "amount_snapshot_ntd": None,
            "historical_event": None,
            "historical_payment_date": None,
            "recognized_ntd": 0,
        }
        for case_no in cases
    )
    allocations = [
        {
            "case_no": case_no,
            "id": index,
            "entry_type": "receipt",
            "reversed_type": None,
            "obligation_identity": f"{stage}:{case_no}",
            "amount_ntd": amount,
        }
        for index, (case_no, stage, amount) in enumerate(
            ((case_no, stage, amount) for case_no in cases for stage, amount in
             (("deposit", 20), ("first", 40), ("second", 40))),
            start=1,
        )
    ]
    allocations.extend(
        {
            "case_no": case_no,
            "id": len(allocations) + index,
            "entry_type": "receipt",
            "reversed_type": None,
            "obligation_identity": f"adjustment:{case_no}",
            "amount_ntd": 30,
        }
        for index, case_no in enumerate(cases, start=1)
    )
    recoveries = [
        {
            "case_no": case_no,
            "recovery_identity": f"client-over-refund-recovery:{case_no}",
            "projection_version": 3,
            "status": "open" if case_no == "CASE-OPEN" else "recovered",
            "original": 200,
            "client_name": "Synthetic",
            "collected": 150 if case_no == "CASE-OPEN" else 200,
            "recognized": 0,
        }
        for case_no in cases
    ]

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params):
            case_scope = set(params)
            if "FROM client_obligations o JOIN client_obligation_events" in sql:
                self.rows = [
                    row for row in obligations
                    if row["case_no"] in case_scope and row["obligation_type"] == "adjustment"
                ]
            elif "FROM client_obligations o JOIN client_ledger_entries" in sql:
                self.rows = [
                    row for row in allocations
                    if row["case_no"] in case_scope and row["obligation_identity"].startswith("adjustment:")
                ]
            elif "FROM client_receipt_overage_dispositions" in sql:
                self.rows = []
            elif "FROM client_over_refund_recoveries recovery" in sql and "AS original" in sql:
                self.rows = [row for row in recoveries if row["case_no"] in case_scope]
            else:
                raise AssertionError(f"Unexpected bounded accounting query: {sql}")
        def fetchall(self): return self.rows

    class Connection:
        def cursor(self): return Cursor()

    projected = query_case_accounting_receivable_items_batch(Connection(), cases)

    stage_items = {
        case_no: tuple(
            ClientAccountingItem(
                f"{stage}:{case_no}", "receivable", stage, "Synthetic", amount, amount, True, "v1",
                "2026-11-01", payment_stage=stage,
            )
            for stage, amount in (("deposit", 20), ("first", 40), ("second", 40))
        )
        for case_no in cases
    }
    open_items = (*stage_items["CASE-OPEN"], *projected["CASE-OPEN"])
    closed_items = (*stage_items["CASE-CLOSED"], *projected["CASE-CLOSED"])
    assert len(projected["CASE-OPEN"]) == len(projected["CASE-CLOSED"]) == 2
    assert projected["CASE-OPEN"][0].obligation_type == "adjustment"
    for case_no in cases:
        adjustment = projected[case_no][0]
        assert (adjustment.expected_ntd, adjustment.actual_ntd, adjustment.remaining_ntd) == (30, 30, 0)
    assert all(item.payment_stage is None for item in projected["CASE-OPEN"])
    assert not {item.identity for item in stage_items["CASE-OPEN"]} & {
        item.identity for item in projected["CASE-OPEN"]
    }
    assert all(item.remaining_ntd == 0 for item in stage_items["CASE-OPEN"] + stage_items["CASE-CLOSED"])
    assert open_items[-1].remaining_ntd == 50
    assert closed_items[-1].remaining_ntd == 0
    assert accounting_workspace_ongoing_completed(
        all(item.remaining_ntd == 0 for item in open_items),
        direct_confirmed=False, scheme="split", saved_scheme="split",
    ) is False
    assert accounting_workspace_ongoing_completed(
        all(item.remaining_ntd == 0 for item in closed_items),
        direct_confirmed=False, scheme="split", saved_scheme="split",
    ) is True


def test_batched_client_receivable_query_skips_empty_scope_and_bounds_case_ids():
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting_receivable_items_batch

    calls = []

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params):
            calls.append((sql, params))
        def fetchall(self): return []

    class Connection:
        def cursor(self): return Cursor()

    connection = Connection()
    assert query_case_accounting_receivable_items_batch(connection, ()) == {}
    assert calls == []

    cases = tuple(f"CASE-{index:03}" for index in range(101))
    result = query_case_accounting_receivable_items_batch(connection, cases)

    assert tuple(result) == cases
    assert len(calls) == 8
    # This bounds unique case IDs per SQL statement; it does not estimate rows scanned or database cost.
    assert all(len(set(params)) <= 100 for _sql, params in calls)
    assert [len(set(params)) for _sql, params in calls] == [100] * 4 + [1] * 4


@pytest.mark.parametrize('with_bank,with_marker', [(False, False), (True, False), (True, True)])
def test_case_get_projects_bank_and_historical_collections_to_strict_http_lists(with_bank, with_marker):
    from types import SimpleNamespace
    from subsystems.finance_import.accounting_workspace import (
        CaseAccounting, AccountingBankFact, HistoricalAccountingMarker, HistoricalAccountingAmount,
    )
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    case = CaseAccounting(
        '115000001', 'Synthetic', 10000, 9900, None, None, 0,
        (ClientAccountingItem('first', 'receivable', '第一期', 'Synthetic', 10000, 9900, True, '1', '2026-11-01', recognized_ntd=100, obligation_type='first'),),
        (), (), (),
        bank_facts=(AccountingBankFact('bank:1', '2026-11-02', 'in', 9900, ('115000001',)),) if with_bank else (),
        historical_marker=HistoricalAccountingMarker(
            '115000001', '歷史原因無法查明', 'synthetic', '2026-11-02',
            (HistoricalAccountingAmount('first', 'receivable', 10000, 9900, 100),),
        ) if with_marker else None,
    )
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_accounting_workspace] = lambda: SimpleNamespace(query=lambda _: case)
    with TestClient(app) as client:
        response = client.get('/cases/115000001/accounting')
    assert response.status_code == 200
    data = response.json()['data']
    assert isinstance(data['bank_facts'], list)
    assert data['client_items'][0]['remaining_ntd'] == 0
    assert data['client_items'][0]['noncash_ntd'] == 100
    assert data['client_items'][0]['obligation_type'] == 'first'
    if with_bank:
        assert data['bank_facts'][0]['cases'] == ['115000001']
    if with_marker:
        assert data['historical_marker']['amounts'][0]['remaining_ntd'] == 100


@pytest.mark.parametrize("body", [
    {"fields": {"交易日": "2026-10-29", "支出": 1000, "備註": "synthetic"}},
    {"fields": {"交易日": "invalid", "支出": -1}},
    {"fields": {}, "duplicate_of": "bank:1"}, {},
])
def test_retired_manual_endpoint_never_opens_storage_or_replays_a_write(body):
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    def forbid_storage():
        pytest.fail("retired manual entry must not open storage")
    app.dependency_overrides[get_statement_archive_application] = forbid_storage
    with TestClient(app) as client:
        response = client.post('/statements/manual',json=body,headers={'Idempotency-Key':'old-operation'})
    assert response.status_code == 410
    assert 'legacy_manual_statement_retired' in response.text
    assert '/cases/' not in response.text


@pytest.mark.parametrize("difference,warning", [(0, None), (30, None), (99, None), (100, None), (101, "under_paid"), (-1, "over_paid"), (-30, "over_paid")])
def test_payment_warning_threshold_is_display_only(difference, warning):
    assert accounting_warning("payable", 10000, 10000 - difference, True) == warning
    assert accounting_warning("payable", 10000, 0, False) is None


def test_receipt_surplus_does_not_use_payment_threshold():
    assert accounting_warning("receivable", 10000, 10001, True) == "over_received"
    assert accounting_warning("receivable", 10000, 9000, True) is None


def test_collection_stage_projection_preserves_effective_facts_zero_and_history():
    from domains.client_finance.reconciliation import PaymentStage
    from domains.finance_import.statement_archive import CollectionStageSource
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import project_collection_stage_sources

    items = (
        ClientAccountingItem("deposit:case", "receivable", "訂金", "Synthetic", 5000, 5000, True, "1", "2026-10-01", payment_stage="deposit"),
        # The 8,000 is the effective net after a 2,000 receipt reversal.
        ClientAccountingItem("first:case", "receivable", "第一期", "Synthetic", 12000, 8000, True, "1", "2026-11-01", payment_stage="first"),
    )
    normal = project_collection_stage_sources(items, ClientCasePaymentTerms(zero_stages=frozenset({PaymentStage.SECOND})))
    assert normal == (
        CollectionStageSource("deposit", 5000, 5000, "2026-10-01"),
        CollectionStageSource("first", 12000, 8000, "2026-11-01"),
        CollectionStageSource("second", 0, 0, None),
    )

    historical = project_collection_stage_sources(
        (items[0],), ClientCasePaymentTerms(historical_stages=True),
    )
    assert historical == (CollectionStageSource("deposit", 5000, 5000, "2026-10-01"),)
    assert project_collection_stage_sources((), ClientCasePaymentTerms()) == ()


def test_accounting_query_failure_is_not_projected_as_empty_collection():
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace

    class State:
        def case_client(self, _): return "Synthetic"

    def unavailable_client(*_, **__):
        raise RuntimeError("client query unavailable")

    with pytest.raises(RuntimeError, match="client query unavailable"):
        AccountingWorkspace(State(), unavailable_client, lambda *_, **__: ((), ())).query("case")


def test_opposing_differences_never_cancel_individual_warnings():
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    class State:
        def case_client(self, _): return "Synthetic"
        def dismissed(self, _, *, for_update=False): return {}
    items = tuple(ClientAccountingItem(f"refund:{i}", "payable", "客戶退款", "Synthetic", 10000, actual, True, "1:0:0", None) for i, actual in enumerate((9850, 10150)))
    result = AccountingWorkspace(State(), lambda *_, **__: (items, ()), lambda *_, **__: ((), ())).query("case")
    assert result.payable_ntd - result.paid_ntd == 0
    assert result.pending_warning_count == 2
    assert {row.kind for row in result.warnings} == {"under_paid", "over_paid"}


@pytest.mark.parametrize('obligation_type,entry_type,direction', [('deposit','receipt','receivable_from_client'),('subsidy_return','subsidy_return','payable_to_client'),('subsidy_return','subsidy_advance','payable_to_client')])
def test_client_accounting_uses_remaining_and_effective_allocations_after_date_only_event(obligation_type,entry_type,direction):
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, _):
            if "FROM client_obligations o" in sql:
                self.rows = [{"obligation_identity": "deposit:case", "obligation_type": obligation_type, "direction": direction, "due_date": None, "status": "settled", "amount_due_ntd": 0, "projection_version": 2, "after_amount_ntd": 0, "account_version": 3, "client_name": "Synthetic", "confirmation_kind": None, "historical_event": None}]
            elif 'HAVING unallocated_ntd>0' in sql:
                self.rows = []
            elif "FROM client_ledger_entries l" in sql:
                self.rows = [{"id": 1, "entry_type": entry_type, "occurred_on": "2026-10-29", "reversal_of_entry_id": None, "reversed_type": None, "obligation_identity": "deposit:case", "amount_ntd": 10000, "format_id": "sinopac"}]
            else:
                self.rows = []
        def fetchall(self): return self.rows
    class Connection:
        def cursor(self): return Cursor()
    items, transactions = query_case_accounting(Connection(), "case")
    assert items[0].expected_ntd == items[0].actual_ntd == 10000
    assert len(transactions) == 1


@pytest.mark.parametrize("bank,direction,result", [
    ("sinopac", "incoming", "receivable"), ("sinopac", "outgoing", "payable"),
    ("taishin", "incoming", "government_subsidy"), ("taishin", "outgoing", "subsidy_return"),
])
def test_bank_types_preserve_owner_classification_boundary(bank, direction, result):
    assert bank_import_type(bank, direction) == result


def test_full_export_keeps_both_bank_columns_and_text_without_formulas():
    class Archive:
        def export_rows(self):
            return (
                StatementExportRow("bank:1", "sinopac", "reconciled", ("115000001",), (("帳號", "000001"), ("備註", "=1+1"), ("更正註記", "Y")), "訂金+第一期(組合銷帳)"),
                StatementExportRow("bank:2", "taishin", "reconciled", ("115000002",), (("台新原欄", "000002"), ("備註", "+cmd")), "補助轉交月嫂"),
            )
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_statement_archive_application] = Archive
    app.dependency_overrides[get_accounting_workspace] = lambda: object()
    with TestClient(app) as client:
        response = client.get("/statements/export")
    assert response.status_code == 200 and response.headers["X-Statement-Count"] == "2"
    workbook = load_workbook(BytesIO(response.content), data_only=False)
    assert workbook.sheetnames == ["永豐", "台新"]
    sheet = workbook["永豐"]
    headers = [cell.value for cell in sheet[1]]
    assert "明細識別" not in headers and "資料來源" not in headers
    assert headers[-2:] == ["款項用途", "關聯案件"]
    assert sheet["A2"].value == "000001" and sheet["M2"].data_type == "s"
    assert sheet["M2"].value == "=1+1" and sheet.auto_filter.ref
    assert sheet.cell(2, headers.index("款項用途") + 1).value == "訂金+第一期(組合銷帳)"
    assert sheet.cell(2, headers.index("關聯案件") + 1).value == "115000001"
    taishin_sheet = workbook["台新"]
    taishin_headers = [cell.value for cell in taishin_sheet[1]]
    assert "明細識別" not in taishin_headers and "資料來源" not in taishin_headers
    assert taishin_sheet["A2"].value == "000002"
    assert taishin_sheet.cell(2, taishin_headers.index("款項用途") + 1).value == "補助轉交月嫂"


def test_format_export_purpose_covers_single_and_combined_reconciliation_items():
    from infrastructure.mysql.finance_statement_archive_repository import format_export_purpose

    assert format_export_purpose("sinopac", [{"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": "deposit", "item_identity": "deposit:1"}]) == "訂金"
    assert format_export_purpose("sinopac", [{"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": "first", "item_identity": "first:1"}]) == "第一期"
    assert format_export_purpose("sinopac", [{"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": "second", "item_identity": "second:1"}]) == "第二期"
    assert format_export_purpose("sinopac", [
        {"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": "first", "item_identity": "first:1"},
        {"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": "deposit", "item_identity": "deposit:1"},
    ]) == "訂金+第一期(組合銷帳)"
    assert format_export_purpose("sinopac", [
        {"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": "deposit", "item_identity": "deposit:1"},
        {"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": "first", "item_identity": "first:1"},
        {"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": "second", "item_identity": "second:1"},
    ]) == "訂金+第一期+第二期(組合銷帳)"
    assert format_export_purpose("sinopac", [{"proof_source": "staff_payout", "entry_type": "payout", "obligation_type": None, "item_identity": "staff:1"}]) == "月嫂薪資"
    assert format_export_purpose("sinopac", [
        {"proof_source": "staff_payout", "entry_type": "payout", "obligation_type": None, "item_identity": "staff:1"},
        {"proof_source": "staff_payout", "entry_type": "payout", "obligation_type": None, "item_identity": "staff:2"},
    ]) == "月嫂薪資(組合銷帳)"
    assert format_export_purpose("taishin", [{"proof_source": "staff_payout", "entry_type": "payout", "obligation_type": None, "item_identity": "staff:1"}]) == "補助轉交月嫂"
    assert format_export_purpose("sinopac", [{"proof_source": "client_ledger", "entry_type": "refund", "obligation_type": "refund", "item_identity": "refund:1"}]) == "客戶退款"
    assert format_export_purpose("sinopac", [{"proof_source": "client_ledger", "entry_type": "refund", "obligation_type": "refund", "item_identity": "client-cancellation:1"}]) == "取消結算退款"
    assert format_export_purpose("taishin", [{"proof_source": "client_ledger", "entry_type": "subsidy_return", "obligation_type": "subsidy_return", "item_identity": "sub:1"}]) == "退客戶先墊補助"
    assert format_export_purpose("sinopac", [{"proof_source": "client_ledger", "entry_type": "reversal", "obligation_type": "refund", "item_identity": "refund:1"}]) == "客戶退匯"
    assert format_export_purpose("taishin", [
        {"proof_source": "government_subsidy", "entry_type": "incoming", "obligation_type": None, "item_identity": "10"},
        {"proof_source": "government_subsidy", "entry_type": "incoming", "obligation_type": None, "item_identity": "10"},
    ]) == "政府補助"
    assert format_export_purpose("taishin", [{"proof_source": "government_subsidy", "entry_type": "outgoing", "obligation_type": None, "item_identity": "11"}]) == "政府補助差額退回"
    assert format_export_purpose("sinopac", [{"proof_source": "staff_overpayment_recovery", "entry_type": "cash_recovered", "obligation_type": None, "item_identity": "rec:1"}]) == "月嫂超付追償"
    assert format_export_purpose("sinopac", [
        {"proof_source": "client_ledger", "entry_type": "receipt", "obligation_type": None, "item_identity": None},
        {"proof_source": "client_over_refund_recovery", "entry_type": "collected", "obligation_type": None, "item_identity": "crec:1"},
    ]) == "客戶退款超付追償"


def test_historical_reference_export_is_separate_readonly_and_preserves_text():
    class Archive:
        def legacy_reference_rows(self):
            return (StatementExportRow('manual:1','manual','reference',(),(('備註','=1+1'),('原欄位','000001'))),)
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[require_admin]=lambda:object()
    app.dependency_overrides[get_statement_archive_application]=Archive
    with TestClient(app) as client:response=client.get('/statements/manual/export')
    assert response.status_code==200 and response.headers['X-Statement-Count']=='1'
    assert response.headers['Cache-Control']=='no-store'
    assert 'manual-statement-references.xlsx' in response.headers['Content-Disposition']
    workbook=load_workbook(BytesIO(response.content),data_only=False)
    assert workbook.sheetnames==['歷史人工備查']
    sheet=workbook.active;headers=[cell.value for cell in sheet[1]]
    assert sheet.cell(2,headers.index('備註')+1).value=='=1+1'
    assert sheet.cell(2,headers.index('備註')+1).data_type=='s'
    assert sheet.cell(2,headers.index('原欄位')+1).value=='000001'
    assert sheet.cell(2,headers.index('資料來源')+1).value=='歷史人工備查（不代表已核銷）'


def test_export_failure_never_returns_partial_workbook_and_requires_authorization():
    class Archive:
        def export_rows(self):
            raise ValueError("sensitive raw data must not appear")
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_statement_archive_application] = Archive
    with TestClient(app) as client:
        response = client.get("/statements/export")
        assert response.status_code == 422
        assert "sensitive raw" not in response.text
        def deny():
            raise HTTPException(403, "forbidden")
        app.dependency_overrides[require_admin] = deny
        app.dependency_overrides[get_accounting_workspace] = lambda: object()
        for path in ("/statements/export", "/statements/manual/export", "/cases/115000001/accounting", "/accounting/warnings"):
            assert client.get(path).status_code == 403


def test_empty_export_explicitly_identifies_zero_rows_without_fabricating_facts():
    class Archive:
        def export_rows(self): return ()
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_statement_archive_application] = Archive
    with TestClient(app) as client:
        response = client.get("/statements/export")
    assert response.status_code == 200 and response.headers["X-Statement-Count"] == "0"
    workbook = load_workbook(BytesIO(response.content))
    assert workbook.sheetnames == ["無成功明細（0筆）"]
    assert workbook.active.max_row == 1


# Monthly reporting is a query projection, never a second financial writer.
def _monthly_query():
    from datetime import date
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace, AccountingBankFact
    from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery
    class State:
        def case_client(self, case_no): return case_no
        def dismissed(self, *_args, **_kwargs): return {}
    items = {
        "S1": (ClientAccountingItem("s1", "receivable", "第一期", "client", 10000, 10000, True, "1", "2026-09-20"),),
        "S2": (ClientAccountingItem("s2", "payable", "退款", "client", 2000, 0, False, "1", None),),
        "N1": (ClientAccountingItem("n1", "receivable", "第一期", "client", 500, 500, True, "1", "2026-10-20"),),
        "H1": (ClientAccountingItem("h1", "receivable", "歷史款", "client", 777, 700, True, "1", "2026-10-20"),),
    }
    class Source:
        def recognitions(self,start,end):return ()
        def case_categories(self): return {"S1":"subsidy", "S2":"subsidy", "N1":"non_citizen", "H1":"subsidy"}
        def reporting_cases(self, start, end): return tuple(items)
        def historical_markers(self): return ("H1",)
        def bank_facts(self, start, end): return (
            AccountingBankFact("bank:1", "2026-10-10", "in", 9000, ("S1",)),
            AccountingBankFact("bank:2", "2026-10-12", "in", 1000, ("S1",)),
            AccountingBankFact("bank:3", "2026-10-15", "in", 90000, ("S1", "S2")),
            AccountingBankFact("bank:4", "2026-10-15", "in", 500, ("N1",)),
            AccountingBankFact("bank:5", "2026-10-15", "in", 700, ("H1",)),
        )
    workspace = AccountingWorkspace(State(), lambda case_no, **_: (items[case_no], ()), lambda *_, **__: ((), ()))
    return MonthlyAccountingQuery(Source(), workspace.query), date(2026, 10, 30)


def test_monthly_due_cohorts_bank_cash_and_historical_scope_are_distinct():
    query, today = _monthly_query()
    result = query.query("2026-09", "2026-10", "subsidy", today=today)
    september, october = result.rows
    assert september.expected_in_ntd == september.received_ntd == 10000
    assert september.cash_in_ntd == 0
    assert october.expected_in_ntd == 0 and october.cash_in_ntd == 100000
    assert [bank.amount_ntd for bank in october.bank_facts] == [9000, 1000, 90000]
    assert result.excluded_cases == ("H1",) and result.undated_item_count == 1
    all_cases = query.query("2026-09", "2026-10", "all", today=today)
    assert all_cases.rows[1].cash_in_ntd == 100500
    assert all_cases.rows[1].expected_in_ntd == 500


def test_recognition_uses_actual_confirmation_month_without_changing_due_or_bank_months():
    from datetime import date
    from subsystems.finance_import.monthly_accounting import AccountingRecognition
    query,_=_monthly_query()
    query.source.recognitions=lambda *_:(AccountingRecognition('loss:1',('S1',),'loss',100,'2026-11-02'),
        AccountingRecognition('historical:1',('H1',),'loss',77,'2026-11-02'))
    report=query.query('2026-09','2026-11','subsidy',today=date(2026,11,30))
    assert report.rows[0].expected_in_ntd==10000
    assert report.rows[1].cash_in_ntd==100000 and report.rows[2].cash_in_ntd==0
    assert [(e.identity,e.confirmed_on,e.amount_ntd) for e in report.recognitions]==[('loss:1','2026-11-02',100)]
    assert report.recognition_unavailable_reason is None
    query.source.recognitions=lambda *_:(AccountingRecognition('mixed:1',('S1','H1'),'loss',100,'2026-11-02'),)
    report=query.query('2026-09','2026-11','all',today=date(2026,11,30))
    assert not report.recognitions and report.recognition_unavailable_reason=='mixed_accounting_recognition_scope'


@pytest.mark.parametrize("start,end,category", [("2026-13","2026-14","all"), ("2026-11","2026-10","all"), ("2026-9","2026-10","all"), ("2026-09","2026-10","unknown")])
def test_monthly_invalid_range_does_not_query_bank_sources(start, end, category):
    query, today = _monthly_query()
    with pytest.raises(ValueError): query.query(start, end, category, today=today)


def test_monthly_does_not_invent_a_split_for_mixed_historical_bank_sources():
    from subsystems.finance_import.accounting_workspace import AccountingBankFact
    query, today = _monthly_query()
    query.source.bank_facts = lambda *_: (AccountingBankFact("bank:mixed", "2026-10-15", "out", 1000, ("S1", "H1")),)
    report = query.query("2026-09", "2026-10", "all", today=today)
    assert report.cash_unavailable_reason == 'mixed_accounting_bank_scope'
    assert report.rows[0].expected_in_ntd == 10000
    assert all(row.cash_in_ntd is None and row.cash_out_ntd is None for row in report.rows)


def test_shared_bank_scope_does_not_block_due_export_or_publish_zero_cash_totals():
    from functools import partial
    from api.dependencies.finance_import import get_monthly_accounting_query
    from subsystems.finance_import.accounting_workspace import AccountingBankFact
    query,today=_monthly_query()
    query.source.bank_facts=lambda *_:(AccountingBankFact('bank:mixed','2026-10-15','out',1000,('S1','H1')),)
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[require_admin]=lambda:object()
    app.dependency_overrides[get_monthly_accounting_query]=lambda:type('Query',(),{'query':staticmethod(partial(query.query,today=today))})()
    with TestClient(app) as client:
        params={'start_month':'2026-09','end_month':'2026-10','category':'all'}
        response=client.get('/accounting/monthly',params=params)
        assert response.status_code==200 and response.json()['data']['rows'][0]['cash_in_ntd'] is None
        assert client.get('/accounting/monthly/export',params={**params,'basis':'due'}).status_code==200
        assert client.get('/accounting/monthly/export',params={**params,'basis':'cash'}).status_code==503


def test_receivable_items_use_due_month_and_keep_unknown_dates_out_of_monthly_money():
    from dataclasses import replace
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    query,_=_monthly_query()
    original=query.case_query
    def case_query(case_no):
        case=original(case_no)
        return replace(case,client_items=(*case.client_items,ClientAccountingItem('undated-receivable','receivable','未定日期款','client',300,0,False,'1',None))) if case_no=='S2' else case
    query.case_query=case_query
    september=query.receivables('2026-09','subsidy')
    assert [item.identity for item in september.items]==['s1'] and september.undated_count==1
    assert [item.identity for item in query.receivables('2026-10','all').items]==['n1']
    assert {item.identity for item in query.receivables(None,'all').items}=={'s1','n1'}
    unknown=query.receivables(None,'subsidy',undated_only=True)
    assert [item.identity for item in unknown.items]==['undated-receivable'] and unknown.items[0].due_date is None
    from api.dependencies.finance_import import get_monthly_accounting_query
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[require_admin]=lambda:object()
    app.dependency_overrides[get_monthly_accounting_query]=lambda:query
    with TestClient(app) as client:
        response=client.get('/accounting/receivables',params={'due_month':'2026-10','category':'all'})
        assert response.status_code==200 and response.json()['data']['items'][0]['identity']=='n1'
        response=client.get('/accounting/receivables',params={'category':'all','undated_only':'true'})
        assert response.status_code==200 and response.json()['data']['items'][0]['due_date'] is None
        assert client.get('/accounting/receivables',params={'due_month':'wrong'}).status_code==422


def test_historical_marker_is_version_checked_replayable_and_does_not_mutate_money():
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace, HistoricalAccountingMarker, AccountingConflict
    item = ClientAccountingItem("old", "receivable", "歷史款", "client", 10000, 9900, True, "v1", "2026-10-20")
    class State:
        marked = None
        command = None
        def case_client(self, _): return "client"
        def dismissed(self, *_args, **_kwargs): return {}
        def marker(self, _): return self.marked
        def marker_command(self, key): return self.command if key == "same-command" else None
        def begin(self): pass
        def commit(self): pass
        def rollback(self): pass
        def mark(self, case, reason, actor, versions, key, amounts):
            self.marked = HistoricalAccountingMarker(case, reason, actor, "2026-11-02", amounts)
            self.command = case, reason, actor, versions
    state = State()
    app = AccountingWorkspace(state, lambda *_args, **_: ((item,), ()), lambda *_args, **_: ((), ()))
    with pytest.raises(AccountingConflict): app.mark_historical("H1", "無法還原原因", {"old":"stale"}, "other", "actor")
    assert state.marked is None
    marker = app.mark_historical("H1", "無法還原原因", {"old":"v1"}, "same-command", "actor")
    assert app.mark_historical("H1", "無法還原原因", {"old":"v1"}, "same-command", "actor") == marker
    assert (item.expected_ntd, item.actual_ntd, item.remaining_ntd) == (10000, 9900, 100)
    assert (marker.amounts[0].expected_ntd, marker.amounts[0].actual_ntd, marker.amounts[0].remaining_ntd) == (10000, 9900, 100)
    with pytest.raises(AccountingConflict): app.mark_historical("H1", "不同原因", {"old":"v1"}, "same-command", "actor")


def test_monthly_route_and_export_share_the_same_figures():
    from api.dependencies.finance_import import get_monthly_accounting_query
    query, today = _monthly_query()
    class Application:
        def query(self, start, end, category): return query.query(start, end, category, today=today)
    app = FastAPI(); app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_monthly_accounting_query] = Application
    with TestClient(app) as client:
        response = client.get("/accounting/monthly?start_month=2026-09&end_month=2026-10&category=subsidy")
        assert response.status_code == 200
        assert response.json()["data"]["rows"][1]["cash_in_ntd"] == 100000
        download = client.get("/accounting/monthly/export?start_month=2026-09&end_month=2026-10&category=subsidy&basis=cash")
        assert download.status_code == 200
        sheet = load_workbook(BytesIO(download.content), data_only=True).active
        assert list(sheet.values)[-1] == ("合計", 100000, 0, 100000)
        assert client.get("/accounting/monthly?start_month=2026-11&end_month=2026-10").status_code == 422


@pytest.mark.parametrize('bank,direction,proof,flow', [
    ('sinopac','incoming','receipt','C'), ('taishin','incoming','government','G'),
    ('sinopac','outgoing','staff','PS'), ('taishin','outgoing','staff','PT'),
    ('sinopac','outgoing','refund','RS'), ('taishin','outgoing','subsidy_return','RT'),
])
def test_six_cash_flows_require_bank_direction_and_unique_owner_proof(bank, direction, proof, flow):
    from infrastructure.mysql.monthly_accounting_repository import _cash_flow
    row = {'format_id':bank, 'direction':direction, proof+'_proof':True}
    assert _cash_flow(row) == (bank, flow)
    assert _cash_flow({**row, proof+'_proof':False}) == (bank, None)
    other = 'refund' if proof != 'refund' else 'staff'
    assert _cash_flow({**row, other+'_proof':True}) == (bank, None)
    assert _cash_flow({**row, 'direction':'outgoing' if direction=='incoming' else 'incoming'}) == (bank, None)


@pytest.mark.parametrize(
    "total,subsidy,received,pt,rt,g,ambiguous,expected,source,reason",
    [
        (48000, 12000, 36000, False, False, False, False, "split", "receipt", None),
        (48000, 12000, 48000, True, False, False, False, "split", "bank", None),
        (48000, 12000, 48000, False, True, False, False, "advance", "bank", None),
        (48000, 12000, 48000, False, False, True, False, "unknown", None, "subsidy_payout_missing"),
        (48000, 12000, 0, True, False, False, False, "unknown", None, "subsidy_receipt_missing"),
        (48000, 12000, 0, False, True, False, False, "unknown", None, "subsidy_receipt_missing"),
        (48000, 12000, 49000, True, False, False, False, "unknown", None, "subsidy_receipt_over_total"),
        (48000, 12000, 48000, True, True, False, False, "unknown", None, "subsidy_payout_conflict"),
        (48000, 12000, 36000, False, True, False, False, "unknown", None, "subsidy_payout_conflict"),
        (48000, 12000, 36000, False, False, False, True, "unknown", None, "subsidy_evidence_ambiguous"),
        (48000, 12000, 41000, False, False, False, False, "unknown", None, "subsidy_receipt_difference_mismatch"),
        (None, 12000, 36000, False, False, False, False, "unknown", None, "subsidy_case_total_unknown"),
        (48000, None, 36000, False, False, False, False, "unknown", None, "subsidy_amount_unknown"),
    ],
)
def test_scheme_gate_uses_reconciled_receipts_and_subsidy_payouts(
    total, subsidy, received, pt, rt, g, ambiguous, expected, source, reason,
):
    from domains.finance_import.statement_archive import ReconciledSubsidyEvidence, case_accounting_scheme
    receipts = (("client:1", received),) if received else ()
    evidence = ReconciledSubsidyEvidence(receipts, ("bank:2",) if pt else (),
                                        ("bank:3",) if rt else (), g, ambiguous)
    decision = case_accounting_scheme(total, subsidy, evidence)
    assert (decision.scheme, decision.source, decision.pending_reason) == (expected, source, reason)
    assert ("client:1" in decision.evidence_identities) == (source is not None)


@pytest.mark.parametrize('identity,hours,limit', [('補助市民',11,12),('補助市民',12,12),('原住民',79,80),('原住民',80,80)])
def test_full_subsidy_case_does_not_require_customer_receipts_or_three_zero_stage_records(identity,hours,limit):
    from decimal import Decimal
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    class State:
        def case_client(self, _): return 'Synthetic'
        def dismissed(self, _, **kwargs): return {}
    terms = ClientCaseFunding('CASE-FULL',identity,Decimal(hours),Decimal(limit),12000)
    result = AccountingWorkspace(State(),lambda *a,**kw:((),()),lambda *a,**kw:((),()),
        subsidy=lambda _:None,payment_terms=lambda _:ClientCasePaymentTerms(terms)).query('CASE-FULL')
    assert result.scheme == 'split'
    assert result.customer_amount_ntd == 0 and result.customer_fully_received is True
    assert result.staff_receivable_ntd == result.subsidy_ntd == 12000
    assert not result.scheme_conflict
    assert result.full_subsidy is True
    assert result.staff_items == () and result.client_items == ()
    # A read-only full-subsidy fact must survive the strict HTTP boundary even
    # before Payroll has established an obligation.
    from api.routes.finance_statement_workspace import _case_view
    projected = _case_view(result).model_dump(mode='json')
    assert projected['full_subsidy'] is True
    assert projected['staff_items'] == [] and projected['client_items'] == []


def test_full_subsidy_effective_scheme_outweighs_old_advance_confirmation():
    from datetime import date
    from decimal import Decimal
    from domains.finance_import.statement_archive import CaseSubsidyPlan, SubsidyPlanEvent
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    from api.routes.finance_statement_workspace import _case_view

    class State:
        def case_client(self, _): return 'Synthetic'
        def dismissed(self, _, **kwargs): return {}

    plan = CaseSubsidyPlan('CASE-FULL', 1, (
        SubsidyPlanEvent(1, 'advance', 'synthetic', '2026-11-05T00:00:00+00:00'),
    ))
    terms = ClientCasePaymentTerms(
        ClientCaseFunding('CASE-FULL', '原住民', Decimal(80), Decimal(80), 12000),
        service_end_date=date(2026, 11, 12),
    )
    result = AccountingWorkspace(
        State(), lambda *a, **kw: ((), ()), lambda *a, **kw: ((), ()),
        payment_terms=lambda _: terms, plan=lambda _: plan,
    ).query('CASE-FULL')
    projected = _case_view(result).model_dump(mode='json')
    assert projected['full_subsidy'] is True and projected['scheme'] == 'split'
    assert projected['ongoing_completed'] is False
    assert projected['client_items'] == [] and projected['staff_items'] == []
    assert all(payment['recipient'] == 'staff' for payment in projected['subsidy_payments'])
    assert projected['subsidy_plan']['events'][0]['scheme'] == 'advance'


def test_full_subsidy_conflicting_existing_customer_charge_is_preserved_for_review():
    from decimal import Decimal
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding, ClientCasePaymentTerms, ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    class State:
        def case_client(self, _): return 'Synthetic'
        def dismissed(self, _, **kwargs): return {}
    item=ClientAccountingItem('original','receivable','訂金','Synthetic',500,500,True,'1',None,payment_stage='deposit')
    terms=ClientCaseFunding('CASE-FULL','原住民',Decimal(80),Decimal(80),12000)
    result=AccountingWorkspace(State(),lambda *a,**kw:((item,),()),lambda *a,**kw:((),()),
        payment_terms=lambda _:ClientCasePaymentTerms(terms)).query('CASE-FULL')
    assert result.scheme == 'unknown' and result.scheme_conflict
    assert result.client_items[0].expected_ntd == result.client_items[0].actual_ntd == 500
    assert result.full_subsidy is False and result.zero_stages == ()


def test_full_subsidy_query_keeps_noncash_period_value_as_conflict():
    from decimal import Decimal
    from subsystems.client_finance.case_accounting_query import (
        ClientAccountingItem, ClientCaseFunding, ClientCasePaymentTerms,
    )
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace

    class State:
        def case_client(self, _): return 'Synthetic'
        def dismissed(self, _, **kwargs): return {}

    item = ClientAccountingItem(
        'waiver', 'receivable', '第一期減免', 'Synthetic', 0, 0, True, '1', None,
        payment_stage='first', recognized_ntd=500,
    )
    terms = ClientCasePaymentTerms(
        ClientCaseFunding('CASE-FULL', '原住民', Decimal(80), Decimal(80), 12000),
    )
    result = AccountingWorkspace(
        State(), lambda *a, **kw: ((item,), ()), lambda *a, **kw: ((), ()),
        payment_terms=lambda _: terms,
    ).query('CASE-FULL')
    assert result.client_items == (item,)
    assert item.noncash_ntd == 500
    assert result.scheme_conflict and result.full_subsidy is False


@pytest.mark.parametrize('kind', ['adjustment', 'receipt', 'historical_paid', 'unknown_sources'])
def test_historical_full_subsidy_keeps_nonperiod_money_and_unknown_sources(kind):
    from decimal import Decimal
    from subsystems.client_finance.case_accounting_query import (
        ClientAccountingItem, ClientAccountingTransaction, ClientCaseFunding, ClientCasePaymentTerms,
    )
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace

    class State:
        def case_client(self, _): return 'Synthetic'
        def dismissed(self, _, **kwargs): return {}

    item = ClientAccountingItem('original', 'receivable', '原款項', 'Synthetic', 600, 200,
                                True, '1', '2025-01-10', obligation_type='adjustment',
                                payment_evidence='historical_paid' if kind == 'historical_paid' else None)
    transaction = ClientAccountingTransaction('receipt:1', 'unallocated', '2025-01-09',
                                               'receipt', 200, 'sinopac')
    funding = ClientCaseFunding('CASE-HISTORY', '補助市民', Decimal(80), Decimal(120), 28000)
    terms = ClientCasePaymentTerms(funding, historical_stages=True)
    if kind == 'unknown_sources':
        terms = ClientCasePaymentTerms(funding, historical_stages=True,
                                      pending_reasons=('historical_client_finance_source_missing',))
    result = AccountingWorkspace(
        State(), lambda *a, **kw: ((item,) if kind in {'adjustment', 'historical_paid'} else (),
                                   (transaction,) if kind == 'receipt' else ()),
        lambda *a, **kw: ((), ()), payment_terms=lambda _: terms,
    ).query('CASE-HISTORY')
    assert result.full_subsidy is False
    assert result.accounting_pending_reasons
    assert result.customer_amount_ntd != 0
    assert result.scheme_conflict is (kind != 'unknown_sources')
    if kind in {'adjustment', 'historical_paid'}:
        assert result.client_items == (item,)
        assert result.customer_amount_ntd == 600
        assert result.customer_paid_ntd == 200
        assert result.client_items[0].remaining_ntd == 400


@pytest.mark.parametrize('staff_amount', [None, 5600])
def test_historical_full_subsidy_does_not_invent_or_hide_staff_debt(staff_amount: int | None) -> None:
    """STAR: query historical roots without inventing debt or treating a mismatch as holiday pay."""
    from decimal import Decimal
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem

    class State:
        def case_client(self, _): return 'Synthetic'
        def dismissed(self, _, **kwargs): return {}

    terms = ClientCasePaymentTerms(
        ClientCaseFunding('CASE-HISTORY', '原住民', Decimal(80), Decimal(80), 2800),
        historical_stages=True,
    )
    staff_items = () if staff_amount is None else (
        StaffAccountingItem('original-service', 'payable', '月嫂服務費', 'Synthetic',
                            staff_amount, 0, False, '1', None),
    )
    def historical_case_total_must_not_be_repriced(_: str) -> int | None:
        raise AssertionError('historical accounting must not require ordinary holiday pricing facts')

    result = AccountingWorkspace(
        State(), lambda *a, **kw: ((), ()), lambda *a, **kw: (staff_items, ()),
        payment_terms=lambda _: terms, subsidy=lambda _: 2800,
        case_total=historical_case_total_must_not_be_repriced,
    ).query('CASE-HISTORY')
    assert result.full_subsidy is (staff_amount is None)
    assert result.customer_amount_ntd == (0 if staff_amount is None else None)
    assert result.client_items == () and result.zero_stages == ()
    assert result.staff_receivable_ntd == staff_amount
    assert result.scheme_conflict is (staff_amount is not None)
    assert ('staff_total_amount_conflict' in result.accounting_pending_reasons) is (staff_amount is not None)
    assert result.staff_items == staff_items
    if staff_amount is None:
        assert result.customer_burden_ntd == 0
        assert result.payable_ntd is None and result.paid_ntd is None
    assert result.historical_stages is True


@pytest.mark.parametrize('identity,expected', [(None, None), ('', None), ('來源未知', None),
                                             ('一般市民', False), ('非市民', False),
                                             ('補助市民', True), ('原民', True)])
def test_full_subsidy_unknown_identity_remains_distinct_from_inapplicable(identity, expected):
    from decimal import Decimal
    from domains.client_finance.subsidy_coverage import is_full_subsidy_case
    assert is_full_subsidy_case(identity, Decimal(80), Decimal(120)) is expected


@pytest.mark.parametrize('identity,cap,adopted_hours,has_account,expected,reason', [
    ('補助市民', 120, None, True, True, None),
    ('原住民', 80, None, True, True, None),
    ('補助市民', 120, 128, True, False, None),
    ('補助市民', None, None, True, None, 'historical_subsidy_limit_missing'),
    (None, None, None, True, None, 'historical_client_identity_missing'),
    ('一般市民', None, None, True, False, 'historical_subsidy_limit_missing'),
    ('補助市民', 120, None, False, True, 'historical_client_finance_source_missing'),
])
def test_historical_terms_use_effective_case_limit_and_adopted_uncapped_volume(
        monkeypatch, identity, cap, adopted_hours, has_account, expected, reason):
    from datetime import date
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms
    from infrastructure.mysql import order_terms_read_model, pricing_configuration_repository

    order = dict(case_no='CASE-HISTORY', status='歷史訂單－服務完成', actual_end_date=date(2026, 11, 20),
                 end_date=None, service_days=10, service_hours_per_day=8, floor_fee=0,
                 client_identity_status=identity)
    pricing = (CasePricingTerms(identity, IdentityRule.SOCIAL if identity == '補助市民' else IdentityRule.CITIZEN,
                                Decimal(cap), HourlyRates(350, 300), HourlyRates(350, 300))
               if cap is not None else None)
    monkeypatch.setattr(order_terms_read_model, 'select_order', lambda *args, **kwargs: order)
    monkeypatch.setattr(pricing_configuration_repository, 'load_case_pricing', lambda *args, **kwargs: pricing)

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params):
            assert sql.startswith('SELECT') and params == ('CASE-HISTORY',)
            if 'FROM historical_service_day_projections' in sql:
                self.row = ({'total_actual_service_hours': adopted_hours,
                             'total_actual_service_days': 16, 'historical_floor_fee_ntd': 0}
                            if adopted_hours is not None else None)
            elif 'FROM historical_order_adoption_receipts' in sql:
                self.row = {'id': 1}
            elif 'LEFT JOIN client_finance_accounts a ON a.case_no=r.case_no' in sql:
                self.rows = ({'case_no': 'CASE-HISTORY', 'aggregate_version': 0 if has_account else None,
                              'has_cash_entries': 0},)
            elif 'FROM finance_import_rows fir' in sql:
                self.rows = ()
            else:
                assert 'FROM historical_client_payment_projections' in sql
                self.rows = ()
        def fetchone(self): return self.row
        def fetchall(self): return self.rows

    class Connection:
        def cursor(self): return Cursor()

    terms = query_case_payment_terms(Connection(), 'CASE-HISTORY')
    assert terms.full_subsidy_eligibility is expected
    assert terms.historical_stages and not terms.zero_stages
    if reason:
        assert reason in terms.pending_reasons
    else:
        assert not terms.pending_reasons
    if terms.funding is not None:
        assert terms.funding.service_hours == Decimal(adopted_hours if adopted_hours is not None else 80)
        assert terms.funding.subsidy_limit == Decimal(cap)


def test_case_cash_and_stage_progress_keep_partial_zero_stage_and_shared_source_distinct():
    from datetime import date
    from dataclasses import replace
    from domains.client_finance.reconciliation import PaymentStage
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace, AccountingBankFact
    class State:
        def case_client(self, _): return 'Synthetic'
        def dismissed(self, *_, **__): return {}
        def marker(self, _): return None
    stages = tuple(ClientAccountingItem(stage,'receivable',stage,'Synthetic',amount,amount,amount>0,'v1','2026-09-20',payment_stage=stage)
                   for stage,amount in [('deposit',0),('first',18000),('second',0)])
    staff = (StaffAccountingItem('staff','payable','服務款','Synthetic',30000,30000,True,'v1','2026-09-30'),)
    banks = (AccountingBankFact('c','2026-10-01','in',18000,('CASE',),'sinopac','C'),
             AccountingBankFact('g','2026-10-02','in',12000,('CASE',),'taishin','G'),
             AccountingBankFact('p','2026-10-03','out',30000,('CASE',),'sinopac','PS'))
    from subsystems.finance_import.accounting_workspace import CaseArrangement
    State.arrangement=lambda self,case_no: CaseArrangement(case_no)
    query=AccountingWorkspace(State(),lambda *_,**__: (stages,()),lambda *_,**__: (staff,()),lambda _:banks,lambda _:12000)
    case=query.query('CASE')
    assert (case.customer_amount_ntd,case.customer_fully_received,case.scheme)==(18000,True,'unknown')
    assert (case.staff_receivable_ntd,case.subsidy_ntd,case.customer_burden_ntd,case.cash_net_ntd)==(30000,12000,18000,0)
    assert case.cash_by_flow=={'C':18000,'G':12000,'PS':30000,'PT':0,'RS':0,'RT':0}
    assert stages[1].due_date=='2026-09-20' and staff[0].due_date=='2026-09-30'
    # Overcollection in another stage must not silently settle the first stage.
    partial=(replace(stages[0],expected_ntd=100,actual_ntd=0),replace(stages[1],actual_ntd=18100),stages[2])
    query.client=lambda *_,**__: (partial,())
    query.payment_terms=lambda _: ClientCasePaymentTerms(service_end_date=date(2026, 10, 20))
    waiting=query.query('CASE')
    assert waiting.scheme=='unknown'
    assert waiting.estimated_subsidy_payment_date=='2026-12-15'
    assert not waiting.subsidy_payments
    query.client=lambda *_,**__: (stages[1:],())
    assert query.query('CASE').customer_fully_received is None
    query.payment_terms=lambda _: ClientCasePaymentTerms(zero_stages=frozenset({PaymentStage.DEPOSIT, PaymentStage.SECOND}))
    query.client=lambda *_,**__: ((stages[1],),())
    confirmed=query.query('CASE')
    assert (confirmed.customer_amount_ntd, confirmed.customer_paid_ntd, confirmed.customer_fully_received) == (18000, 18000, True)
    assert confirmed.collection_progress.stage == 'scheme'
    assert confirmed.client_items == (stages[1],)
    assert set(confirmed.zero_stages) == {'deposit', 'second'}
    from api.routes.finance_statement_workspace import _case_view
    projected = _case_view(confirmed).model_dump(mode='json')
    assert set(projected['zero_stages']) == {'deposit', 'second'}
    assert projected['full_subsidy'] is False
    assert [item['identity'] for item in projected['client_items']] == ['first']
    # Existing formal items are preserved and never also advertised as absent
    # zero-stage evidence, even if old terms include that stage.
    query.client=lambda *_,**__: (stages,())
    assert query.query('CASE').zero_stages == ()
    query.client=lambda *_,**__: ((),())
    unknown=query.query('CASE')
    assert unknown.customer_amount_ntd is None and unknown.customer_paid_ntd is None
    assert unknown.collection_progress.stage == 'first' and not unknown.collection_progress.sources_complete
    query.payment_terms=lambda _: ClientCasePaymentTerms(historical_stages=True)
    historical=query.query('CASE')
    assert historical.zero_stages == () and historical.full_subsidy is False
    assert historical.client_items == () and historical.staff_receivable_ntd == 30000
    assert historical.customer_amount_ntd is None and historical.customer_fully_received is None
    query.client=lambda *_,**__: ((stages[1],),())
    query.bank=lambda _: (replace(banks[1],cases=('CASE','OTHER')),)
    shared=query.query('CASE')
    assert shared.cash_by_flow is None and shared.cash_net_ntd is None
    assert stages[1].actual_ntd==18000 and staff[0].actual_ntd==30000


def test_monthly_six_cash_channels_keep_original_bank_month_and_count_shared_source_once():
    from subsystems.finance_import.accounting_workspace import AccountingBankFact
    query,today=_monthly_query()
    query.source.bank_facts=lambda *_:(
        AccountingBankFact('customer','2026-10-01','in',18000,('S1',),'sinopac','C'),
        AccountingBankFact('government','2026-10-02','in',12000,('S1','S2'),'taishin','G'),
        AccountingBankFact('staff','2026-10-03','out',30000,('S1',),'sinopac','PS'),
    )
    report=query.query('2026-09','2026-10','subsidy',today=today)
    assert report.rows[0].expected_in_ntd==10000 and report.rows[0].cash_by_flow['G']==0
    october=report.rows[1]
    assert october.cash_by_flow=={'C':18000,'G':12000,'PS':30000,'PT':0,'RS':0,'RT':0}
    assert (october.cash_in_ntd,october.cash_out_ntd)==(30000,30000)
    assert len(october.bank_facts)==3
    query.source.bank_facts=lambda *_:(AccountingBankFact('unknown','2026-10-03','out',500,('S1',),'taishin',None),)
    unknown=query.query('2026-09','2026-10','subsidy',today=today).rows[1]
    assert unknown.cash_by_flow is None and unknown.cash_out_ntd==500


def _direct_arrangement_workspace():
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace, AccountingBankFact, ArrangementEvent, CaseArrangement
    class State:
        def __init__(self): self.events=[];self.commands={};self.saved=None
        def case_client(self,case):
            if case!='DIRECT':raise LookupError('accounting_case_not_found')
            return 'Synthetic'
        def dismissed(self,*_,**__): return {}
        def marker(self,_): return None
        def lock_arrangement_case(self,case): self.case_client(case)
        def arrangement(self,case): return CaseArrangement(case,len(self.events),tuple(self.events))
        def arrangement_command(self,key): return self.commands.get(key)
        def append_arrangement(self,case,version,action,reason,actor,key):
            self.events.append(ArrangementEvent(version,action,reason,actor,'2026-11-04T12:00:00+00:00'))
            self.commands[key]=(case,version-1,action,reason,actor)
        def begin(self): self.saved=(self.events[:],dict(self.commands))
        def commit(self): self.saved=None
        def rollback(self): self.events,self.commands=self.saved;self.saved=None
    stages=tuple(ClientAccountingItem(stage,'receivable',stage,'Synthetic',amount,amount,amount>0,'v1','2026-10-01',payment_stage=stage) for stage,amount in [('deposit',0),('first',30000),('second',0)])
    staff=(StaffAccountingItem('staff','payable','月嫂款','Synthetic',30000,0,False,'v1','2026-10-31'),)
    banks=(AccountingBankFact('c','2026-10-02','in',30000,('DIRECT',),'sinopac','C'),)
    state=State()
    from domains.finance_import.statement_archive import ReconciledSubsidyEvidence

    query = AccountingWorkspace(
        state, lambda *_, **__: (stages, ()), lambda *_, **__: (staff, ()),
        lambda _: banks, lambda _: 12000, case_total=lambda *_, **__: 30000,
    )
    def evidence(case_no, *, for_update=False):
        rows = query.bank(case_no)
        return ReconciledSubsidyEvidence(
            receipts=tuple((row.identity, row.amount_ntd) for row in rows if row.cash_flow == 'C'),
            staff_payouts=tuple(row.identity for row in rows if row.cash_flow == 'PT'),
            customer_refunds=tuple(row.identity for row in rows if row.cash_flow == 'RT'),
            government_received=any(row.cash_flow == 'G' for row in rows),
            ambiguous=any(row.cases != (case_no,) for row in rows),
        )
    query.subsidy_evidence = evidence
    return query, state


def test_existing_refunds_remain_readable_after_direct_arrangement():
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    query, _ = _direct_arrangement_workspace()
    existing = query.client
    refunds = (
        ClientAccountingItem("refund", "payable", "一般退款", "Synthetic", 500, 0, False, "v1", None,
                             obligation_type="refund"),
        ClientAccountingItem("historic-subsidy", "payable", "歷史補助", "Synthetic", 800, 800, True, "v1", None,
                             obligation_type="subsidy_return", settled=True),
    )
    query.client = lambda *args, **kwargs: ((*existing(*args, **kwargs)[0], *refunds), ())
    query.confirm_arrangement("DIRECT", "confirm_direct", "確認政府直接退客戶", 0, "direct", "admin")
    case = query.query("DIRECT")
    assert case.scheme == "direct"
    assert case.client_items[-2:] == refunds
    assert [item.source for item in case.subsidy_payments] == ["formal"]


def test_direct_arrangement_confirmation_replay_stale_and_full_correction_history():
    from subsystems.finance_import.accounting_workspace import AccountingConflict
    query,state=_direct_arrangement_workspace()
    original=query.query('DIRECT')
    assert original.scheme=='unknown' and original.can_confirm_direct
    first=query.confirm_arrangement('DIRECT','confirm_direct',' 已確認直付 ',0,'direct-command','admin:1')
    assert first.applied_version==1 and query.query('DIRECT').scheme=='direct'
    assert query.confirm_arrangement('DIRECT','confirm_direct','已確認直付',0,'direct-command','admin:1')==first
    for reason,version,key in [('不同內容',0,'direct-command'),('已確認直付',0,'different-command')]:
        with pytest.raises(AccountingConflict):query.confirm_arrangement('DIRECT','confirm_direct',reason,version,key,'admin:1')
    query.confirm_arrangement('DIRECT','withdraw_direct','更正安排',1,'withdraw-command','admin:2')
    assert query.query('DIRECT').scheme=='unknown'
    query.confirm_arrangement('DIRECT','confirm_direct','再次確認依據',2,'reconfirm-command','admin:3')
    events=state.arrangement('DIRECT').events
    assert [(e.version,e.action,e.actor,e.reason) for e in events]==[(1,'confirm_direct','admin:1','已確認直付'),(2,'withdraw_direct','admin:2','更正安排'),(3,'confirm_direct','admin:3','再次確認依據')]
    assert all(e.created_at for e in events)
    after=query.query('DIRECT')
    assert (after.client_items,after.staff_items,after.bank_facts)==(original.client_items,original.staff_items,original.bank_facts)


@pytest.mark.parametrize('flow,direction,bank',[('G','in','taishin'),('PT','out','taishin'),('RT','out','taishin')])
def test_new_union_subsidy_cash_conflicts_with_recorded_direct_arrangement_without_erasing_it(flow,direction,bank):
    from subsystems.finance_import.accounting_workspace import AccountingBankFact, ArrangementNotReady
    query,state=_direct_arrangement_workspace()
    query.confirm_arrangement('DIRECT','confirm_direct','直付安排依據',0,'direct-command','admin:1')
    original_bank=query.bank
    query.bank=lambda case:(*original_bank(case),AccountingBankFact('later','2026-11-02',direction,12000,('DIRECT',),bank,flow))
    current=query.query('DIRECT')
    assert current.scheme=='unknown' and current.scheme_conflict and current.arrangement.direct_confirmed
    assert not current.can_confirm_direct and len(current.arrangement.events)==1
    with pytest.raises(ArrangementNotReady):query.confirm_arrangement('DIRECT','confirm_direct','衝突不能強套',1,'conflicting-command','admin:1')
    assert len(state.events)==1


def test_incomplete_or_unknown_bank_sources_cannot_be_confirmed_as_direct():
    from dataclasses import replace
    from subsystems.finance_import.accounting_workspace import ArrangementNotReady
    query,state=_direct_arrangement_workspace()
    bank = query.bank
    query.bank = lambda _: ()
    assert query.query('DIRECT').scheme == 'unknown'
    with pytest.raises(ArrangementNotReady):
        query.confirm_arrangement('DIRECT', 'confirm_direct', '尚未齊款', 0, 'incomplete', 'admin')
    query.bank = bank
    bank=query.bank
    query.bank=lambda case:tuple(replace(row,cases=('DIRECT','OTHER')) for row in bank(case))
    assert query.query('DIRECT').cash_by_flow is None
    with pytest.raises(ArrangementNotReady):query.confirm_arrangement('DIRECT','confirm_direct','不可把未分配當零',0,'unknown','admin')
    assert not state.events


def test_arrangement_http_contract_server_actor_strict_input_and_typed_conflicts():
    from types import SimpleNamespace
    query,state=_direct_arrangement_workspace()
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[require_admin]=lambda:SimpleNamespace(id=9,username='ignored-client-name')
    app.dependency_overrides[get_accounting_workspace]=lambda:query
    path='/cases/DIRECT/accounting/arrangement'
    body={'action':'confirm_direct','reason':'確認直付依據','expected_version':0}
    with TestClient(app) as client:
        assert client.get(path).json()['data']['version']==0
        response=client.post(path,json=body,headers={'Idempotency-Key':'http-command'})
        assert response.status_code==200
        assert response.json()['data']['arrangement']['events'][0]['actor']=='admin_user_id:9'
        assert client.post(path,json=body,headers={'Idempotency-Key':'http-command'}).json()['data']['applied_version']==1
        stale=client.post(path,json=body,headers={'Idempotency-Key':'new-command'})
        assert stale.status_code==409 and 'arrangement_source_changed' in stale.text
        assert client.post(path,json={**body,'actor':'spoof'},headers={'Idempotency-Key':'bad'}).status_code==422
        assert client.post(path,json={**body,'expected_version':True},headers={'Idempotency-Key':'bad'}).status_code==422
        assert client.get('/cases/OTHER/accounting/arrangement').status_code==404
        def deny():raise HTTPException(403,'forbidden')
        app.dependency_overrides[require_admin]=deny
        assert client.get(path).status_code==403 and client.post(path,json=body,headers={'Idempotency-Key':'forbidden'}).status_code==403
    assert len(state.events)==1


@pytest.mark.skipif(not __import__('os').getenv('LABOR_UNION_ARRANGEMENT_MYSQL_DATABASE'),reason='requires the explicit synthetic direct-arrangement scenario database')
def test_mysql_direct_arrangement_history_is_append_only_and_remains_contiguous():
    import os
    import pymysql
    from infrastructure.mysql.mysql_adapter import DB_CONFIG
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    database=os.environ['LABOR_UNION_ARRANGEMENT_MYSQL_DATABASE']
    assert database.startswith('lu_test_direct_arr_20261104_') and DB_CONFIG['host'] in {'localhost','127.0.0.1'}
    connection=pymysql.connect(**{**DB_CONFIG,'database':database,'cursorclass':pymysql.cursors.DictCursor,'autocommit':False})
    try:
        state=MySqlAccountingWorkspaceState(connection)
        with pytest.raises(LookupError):state.lock_arrangement_case('direct-20261104')
        connection.rollback()
        before=state.arrangement('DIRECT-20261104')
        assert before.version>=4 and [event.version for event in before.events]==list(range(1,before.version+1))
        for statement in ("UPDATE finance_case_arrangement_events SET reason='must not persist' WHERE case_no=%s AND version=1", "DELETE FROM finance_case_arrangement_events WHERE case_no=%s AND version=1"):
            with connection.cursor() as cursor:
                with pytest.raises(pymysql.MySQLError,match='immutable'):cursor.execute(statement,('DIRECT-20261104',))
            connection.rollback()
        assert state.arrangement('DIRECT-20261104')==before
    finally:
        connection.rollback();connection.close()


@pytest.mark.parametrize("values,stage,remaining,complete", [
    ((('deposit',6000,0),('first',15000,0),('second',9000,0)), 'deposit',6000,True),
    ((('deposit',6000,6000),('first',15000,14000),('second',9000,0)), 'first',1000,True),
    ((('deposit',6000,6000),('first',15000,15000),('second',9000,0)), 'second',9000,True),
    ((('deposit',6000,6000),('first',12000,12000),('second',0,0)), 'scheme',None,True),
    ((('deposit',6000,6000),('second',9000,0)), 'first',None,False),
    ((('deposit',6000,6000),('first',15000,0),('first',15000,0)), 'first',None,False),
])
def test_current_collection_item_uses_one_earliest_unfinished_stage(values,stage,remaining,complete):
    from domains.finance_import.statement_archive import CollectionStageSource, current_collection_progress
    sources=tuple(CollectionStageSource(kind,expected,received,'2026-11-05') for kind,expected,received in values)
    result=current_collection_progress(sources)
    assert (result.stage,result.remaining_ntd,result.sources_complete)==(stage,remaining,complete)
    if remaining is not None:
        assert result.due_date=='2026-11-05'
    assert tuple((source.expected_ntd,source.received_ntd) for source in sources)==tuple((value[1],value[2]) for value in values)


def test_case_query_keeps_original_stage_amounts_and_dates_for_current_item():
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    class State:
        def case_client(self,_):return 'Synthetic'
        def dismissed(self,_,**kwargs):return {}
    items=tuple(ClientAccountingItem(kind,'receivable',kind,'Synthetic',expected,received,received>0,'1','2026-11-05',payment_stage=kind)
                for kind,expected,received in [('deposit',6000,6000),('first',15000,14000),('second',9000,0)])
    result=AccountingWorkspace(State(),lambda *args,**kwargs:(items,()),lambda *args,**kwargs:((),())).query('Synthetic')
    assert result.collection_progress.stage=='first'
    assert result.collection_progress.remaining_ntd==1000
    assert result.collection_progress.due_date=='2026-11-05'
    assert result.client_items==items


def _plan_workspace():
    from domains.finance_import.statement_archive import CaseSubsidyPlan,SubsidyPlanEvent
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    class PlanState:
        def __init__(self): self.events=[];self.commands={};self.commits=0;self.rollbacks=0
        def begin(self): pass
        def lock_arrangement_case(self,case):
            if case!='PLAN-CASE': raise LookupError('accounting_case_not_found')
        def case_client(self,case): self.lock_arrangement_case(case);return 'Synthetic'
        def subsidy_plan(self,case): return CaseSubsidyPlan(case,len(self.events),tuple(self.events))
        def subsidy_plan_command(self,key): return self.commands.get(key)
        def append_subsidy_plan(self,case,version,scheme,actor,key):
            self.commands[key]=(case,version-1,scheme,actor)
            self.events.append(SubsidyPlanEvent(version,scheme,actor,'2026-11-05T00:00:00+00:00'))
        def commit(self): self.commits+=1
        def rollback(self): self.rollbacks+=1
    def no_finance(*args,**kwargs): raise AssertionError('plan setting must not require or mutate financial facts')
    state=PlanState()
    return state,AccountingWorkspace(state,no_finance,no_finance)


@pytest.mark.parametrize('scheme',['split','advance'])
def test_human_plan_can_be_saved_before_collection_without_financial_calls(scheme):
    state,workspace=_plan_workspace()
    result=workspace.save_subsidy_plan('PLAN-CASE',scheme,0,'operation-1','admin:1')
    assert result.applied_version==1 and result.plan.selected_scheme==scheme
    assert state.commits==1 and state.events[0].actor=='admin:1'


def test_manual_plan_replays_original_operation_after_later_change_and_rejects_changed_key():
    from subsystems.finance_import.accounting_workspace import AccountingConflict
    state,workspace=_plan_workspace()
    workspace.save_subsidy_plan('PLAN-CASE','split',0,'operation-1','admin:1')
    workspace.save_subsidy_plan('PLAN-CASE','advance',1,'operation-2','admin:2')
    replay=workspace.save_subsidy_plan('PLAN-CASE','split',0,'operation-1','admin:1')
    assert replay.applied_version==1 and replay.plan.version==2 and len(state.events)==2
    with pytest.raises(AccountingConflict,match='command_changed'):
        workspace.save_subsidy_plan('PLAN-CASE','advance',0,'operation-1','admin:1')
    with pytest.raises(AccountingConflict,match='version_changed'):
        workspace.save_subsidy_plan('PLAN-CASE','advance',0,'operation-new','admin:1')
    assert len(state.events)==2 and state.rollbacks==2


def test_direct_plan_requires_the_arrangement_command():
    from subsystems.finance_import.accounting_workspace import ArrangementNotReady
    state, workspace = _plan_workspace()
    with pytest.raises(ArrangementNotReady, match='direct_arrangement_confirmation_required'):
        workspace.save_subsidy_plan('PLAN-CASE', 'direct', 0, 'operation', 'admin:1')
    assert not state.events and state.rollbacks == 1


@pytest.mark.parametrize('received,selected,completed',[(False,'split',False),(None,'direct',False),(True,None,False),(True,'advance',True),(True,'direct',True)])
def test_ongoing_completion_requires_collection_and_explicit_human_plan(received,selected,completed):
    from domains.finance_import.statement_archive import CaseSubsidyPlan,SubsidyPlanEvent,ongoing_case_completed
    plan=CaseSubsidyPlan('PLAN-CASE',1,(SubsidyPlanEvent(1,selected,'admin','2026-11-05T00:00:00+00:00'),)) if selected else CaseSubsidyPlan('PLAN-CASE')
    assert ongoing_case_completed(received,plan) is completed


def test_manual_plan_body_does_not_accept_forged_actor_or_financial_values():
    from pydantic import ValidationError
    from api.schemas.finance_import import SubsidyPlanBody
    with pytest.raises(ValidationError): SubsidyPlanBody(scheme='direct',expected_version=0,actor='forged')
    with pytest.raises(ValidationError): SubsidyPlanBody(scheme='direct',expected_version=0,amount_ntd=10)

def test_case_manual_supplement_api_endpoint_success(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.dependencies.admin_auth import require_admin
    from api.dependencies.finance_import import get_accounting_workspace
    from api.routes.finance_statement_workspace import router
    from subsystems.finance_import.accounting_workspace import CaseAccounting
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem

    case = CaseAccounting(
        '115000001', 'Test Client', 10000, 10000, None, None, 0,
        (ClientAccountingItem('first', 'receivable', '第一期', 'Test Client', 10000, 10000, True, '1', '2026-11-01', recognized_ntd=0),),
        (), (), (),
    )
    mock_conn = MagicMock()
    from subsystems.finance_import.case_manual_supplement import ManualSupplementResult
    repository = MagicMock()
    repository.reserve_or_replay.return_value = None
    repository.reconcile.return_value = ManualSupplementResult('115000001',101,202,'client_receipt',
        'client-obligation:115000001:deposit',13500,True)
    monkeypatch.setattr('api.routes.finance_statement_workspace.MySqlCaseManualSupplementRepository', lambda _: repository)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(id=1, username="test_admin")
    app.dependency_overrides[get_accounting_workspace] = lambda: SimpleNamespace(
        query=lambda _: case,
        state=SimpleNamespace(connection=mock_conn)
    )

    with TestClient(app) as client:
        res = client.post(
            "/cases/115000001/manual-supplement",
            headers={"Idempotency-Key": "test-key-123"},
            json={
                "bank": "sinopac",
                "direction": "client_receipt",
                "target_item": "client-obligation:115000001:deposit",
                "amount_ntd": 13500,
                "transaction_date": "2026-11-06",
                "reason": "現金繳納"
            }
        )
    assert res.status_code == 200
    assert res.json()["success"] is True
    assert res.json()["data"]["manual_supplement_receipt"]["row_id"] == 101
    assert repository.reconcile.call_args.args[0].actor == 'admin_user_id:1'
    mock_conn.commit.assert_called_once()


def test_case_list_query_filters_all_21_candidates_before_paging():
    from datetime import date

    from subsystems.finance_import.case_list_query import (
        CaseListFact,
        CaseListFilter,
        CaseListPage,
        CaseListSuccess,
        query_case_list,
    )

    rows = tuple(
        CaseListFact(
            case_no=f"CASE-{number:03}",
            timeline_known=True,
            deposit_eligible=True,
            ongoing_completed=False,
            stage="scheme" if number == 21 else "first",
            sources_complete=True,
            due_date=date(2026, 11, 30),
        )
        for number in range(1, 22)
    )
    result = query_case_list(
        CaseListSuccess(rows),
        CaseListFilter("ongoing", "scheme", "all", date(2026, 11, 30)),
        offset=0,
        limit=1,
    )

    assert isinstance(result, CaseListPage)
    assert result.rows[0].case_no == "CASE-021"
    assert result.total_count == 1
    assert result.unknown_timeline_count == 0


def test_case_list_query_distinguishes_source_failure_and_keeps_partial_case_facts():
    from datetime import date

    from subsystems.finance_import.case_list_query import (
        CaseListFailure,
        CaseListFact,
        CaseListFilter,
        CaseListQueryFailure,
        CaseListPage,
        CaseListSuccess,
        query_case_list,
    )

    filters = CaseListFilter("all", None, "action", date(2026, 11, 30))
    failure = query_case_list(CaseListFailure("owner_read_failed"), filters, offset=0, limit=10)
    empty = query_case_list(CaseListSuccess(()), filters, offset=0, limit=10)
    assert isinstance(failure, CaseListQueryFailure)
    assert failure == CaseListQueryFailure("owner_read_failed")
    assert isinstance(empty, CaseListPage)
    assert empty.total_count == 0 and empty.rows == ()

    partial = CaseListFact("CASE-PARTIAL", True, True, None, None, None, None)
    partial_result = query_case_list(CaseListSuccess((partial,)), filters, offset=0, limit=10)
    assert isinstance(partial_result, CaseListPage)
    assert partial_result.rows == (partial,)
    assert partial_result.total_count == 1


def test_case_list_query_does_not_report_failed_stage_reads_as_a_complete_empty_result():
    from datetime import date

    from subsystems.finance_import.case_list_query import (
        CaseListFact,
        CaseListFilter,
        CaseListPage,
        CaseListSuccess,
        query_case_list,
    )

    today = date(2026, 11, 30)
    failed = CaseListFact("CASE-FAILED", True, True, None, None, None, None, accounting_read_failed=True)
    closed = CaseListFact("CASE-CLOSED", True, True, True, None, None, None)
    filters = CaseListFilter("ongoing", "first", "all", today)

    incomplete = query_case_list(CaseListSuccess((failed, closed)), filters, offset=0, limit=20)
    known_empty = query_case_list(CaseListSuccess((closed,)), filters, offset=0, limit=20)

    assert isinstance(incomplete, CaseListPage)
    assert incomplete.rows == () and incomplete.unknown_timeline_count == 0
    assert incomplete.unresolved_accounting_count == 1
    assert isinstance(known_empty, CaseListPage)
    assert known_empty.rows == () and known_empty.unresolved_accounting_count == 0


def test_case_list_query_uses_known_due_date_when_completion_is_unknown():
    from datetime import date

    from subsystems.finance_import.case_list_query import (
        CaseListFact,
        CaseListFilter,
        CaseListPage,
        CaseListSuccess,
        query_case_list,
    )

    today = date(2026, 11, 30)
    known_future = CaseListFact("CASE-FUTURE", True, True, None, "first", True, date(2026, 12, 1))
    pending_unknown_date = CaseListFact("CASE-PENDING", True, True, None, "first", None, None)
    completed = CaseListFact("CASE-COMPLETE", True, True, True, "first", True, date(2026, 12, 1))
    source = CaseListSuccess((known_future, pending_unknown_date, completed))

    future_result = query_case_list(
        source, CaseListFilter("all", None, "future", today), offset=0, limit=10
    )
    action_result = query_case_list(
        source, CaseListFilter("all", None, "action", today), offset=0, limit=10
    )

    assert isinstance(future_result, CaseListPage)
    assert future_result.rows == (known_future,)
    assert isinstance(action_result, CaseListPage)
    assert action_result.rows == (pending_unknown_date,)


def test_case_list_query_returns_final_offset_page_with_full_filtered_count():
    from datetime import date

    from subsystems.finance_import.case_list_query import (
        CaseListFact,
        CaseListFilter,
        CaseListPage,
        CaseListSuccess,
        query_case_list,
    )

    rows = tuple(
        CaseListFact(f"CASE-{number:03}", True, True, False, "first", True, date(2026, 11, 30))
        for number in range(1, 22)
    )
    result = query_case_list(
        CaseListSuccess(rows),
        CaseListFilter("all", None, "all", date(2026, 11, 30)),
        offset=20,
        limit=10,
    )

    assert isinstance(result, CaseListPage)
    assert result.total_count == 21
    assert tuple(row.case_no for row in result.rows) == ("CASE-021",)


def test_case_list_collection_projection_keeps_reversed_scheme_in_progress():
    from domains.client_finance.reconciliation import PaymentStage
    from domains.finance_import.statement_archive import (
        CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent,
    )
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import (
        project_collection_money_summary, project_collection_scheme_summary,
    )

    case_no = 'SYN-COLLECTION-REVERSAL'
    plan = CaseSubsidyPlan(case_no, 1, (
        SubsidyPlanEvent(1, 'advance', 'synthetic', '2026-11-30T00:00:00+00:00',
                         source='bank', bank_row_identity='finance-import-row:3'),
    ))
    item = ClientAccountingItem('client-stage:deposit', 'receivable', '訂金', 'Synthetic', 48000, 48000,
                                True, '1', '2026-11-15', payment_stage='deposit')
    terms = ClientCasePaymentTerms(zero_stages=frozenset((PaymentStage.FIRST, PaymentStage.SECOND)))
    money = project_collection_money_summary(
        terms, (item,), has_client_cash=True, staff_total=48000, gross_total=48000, subsidy=12000,
    )
    still_valid = ReconciledSubsidyEvidence((('client:1', 48000),), (), ('bank:3',), False)
    reversed_payment = ReconciledSubsidyEvidence((('client:1', 48000),), (), (), False)

    assert money.fully_received is True
    good = project_collection_scheme_summary(money, 48000, still_valid, plan, direct=False)
    assert good.scheme == 'advance' and good.ongoing_completed is True
    stale = project_collection_scheme_summary(money, 48000, reversed_payment, plan, direct=False)
    assert stale.reason == 'subsidy_confirmation_evidence_changed'
    assert stale.conflict and not stale.ongoing_completed


def test_finance_case_list_page_filters_before_page_and_preserves_unknown_owner_reads(monkeypatch):
    from datetime import date
    from types import SimpleNamespace

    from domains.finance_import.statement_archive import CollectionProgress
    from subsystems.finance_import import case_list_query as case_list
    from subsystems.orders.summary_query import OrderSummaryItem, OrderSummaryPage

    def order(number):
        return OrderSummaryItem(
            f"CASE-{number:03}", '同名客戶', '訂單成立', None, None, None, None, None, None, None, None,
        )

    orders = tuple(order(number) for number in range(1, 102))
    timeline = tuple(SimpleNamespace(case_no=o.case_no) for o in orders)
    monkeypatch.setattr(case_list, '_deposit_entered', lambda _source: True)
    seen_order_queries = []
    accounting_sizes = []
    def read_orders(request):
        seen_order_queries.append(request.query_text)
        source = orders if request.query_text is None else tuple(o for o in orders if request.query_text in o.case_no)
        if request.after_case_no is not None:
            source = tuple(o for o in source if o.case_no > request.after_case_no)
        return OrderSummaryPage(source[:100], source[99].case_no if len(source) > 100 else None, 'fixture')

    def read_timeline(request):
        source = tuple(t for t in timeline if request.after_case_no is None or t.case_no > request.after_case_no)
        return SimpleNamespace(items=source[:100], next_cursor=source[99].case_no if len(source) > 100 else None)

    def read_accounting(cases):
        accounting_sizes.append(len(cases))
        return {
            case_no: None if case_no == 'CASE-100' else case_list.CaseListAccounting(
                48000, CollectionProgress('first' if case_no == 'CASE-101' else 'deposit', True), False,
            )
            for case_no in cases
        }

    today = date(2026, 11, 30)
    result = case_list.query_finance_case_list_page(
        read_orders, read_timeline, read_accounting, case_list.CaseListFilter('ongoing', 'first', 'all', today),
        query_text=None, after_case_no=None, page_size=20,
    )
    assert tuple(row.order.case_no for row in result.items) == ('CASE-101',)
    assert result.total_count == 1 and result.unresolved_accounting_count == 1
    assert result.unknown_timeline_count == 0 and result.next_cursor is None
    assert accounting_sizes == [100, 1]

    filtered = case_list.query_finance_case_list_page(
        read_orders, read_timeline, read_accounting, case_list.CaseListFilter('ongoing', 'first', 'all', today),
        query_text='CASE-101', after_case_no=None, page_size=20,
    )
    assert filtered.total_count == 1 and filtered.unresolved_accounting_count == 0
    assert filtered.items == result.items and seen_order_queries[-1] == 'CASE-101'

    following = case_list.query_finance_case_list_page(
        read_orders, read_timeline, read_accounting, case_list.CaseListFilter('all', None, 'all', today),
        query_text=None, after_case_no='CASE-020', page_size=20,
    )
    assert following.total_count == 101
    assert (following.items[0].order.case_no, following.next_cursor) == ('CASE-021', 'CASE-040')
