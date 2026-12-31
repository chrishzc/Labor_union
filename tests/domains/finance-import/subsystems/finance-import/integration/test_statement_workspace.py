"""Observable archive validation, download safety and display-only warning rules."""
from io import BytesIO

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest


@pytest.mark.parametrize("status,estimate,staff_total,expected", [
    ("洽談中", None, None, None),
    ("洽談中", 0, None, 0),
    ("洽談中", 120, None, 120),
    ("成立後未服務", None, None, 0),
    ("成立後未服務", None, 120, 120),
])
def test_case_list_total_preserves_unknown_and_formal_zero(
    monkeypatch: pytest.MonkeyPatch, status: str, estimate: int | None,
    staff_total: int | None, expected: int | None,
) -> None:
    from types import SimpleNamespace
    from typing import cast
    from pymysql.connections import Connection
    from domains.finance_import.statement_archive import CaseArrangement, CaseSubsidyPlan, ReconciledSubsidyEvidence
    from infrastructure.mysql import case_list_accounting_repository as repository
    from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms

    case_no = "synthetic-unknown-total"

    def pricing_total(
        _connection: Connection, _case_no: str, *, fallback_to_agreed_estimate: bool = False,
    ) -> int | None:
        return estimate if fallback_to_agreed_estimate else None

    monkeypatch.setattr(repository, "_query_client_items", lambda *_: ())
    monkeypatch.setattr(repository, "_query_staff_total", lambda *_: (staff_total, None, False))
    from subsystems.finance_import.staff_case_settlement import StaffSettlementFacts
    monkeypatch.setattr(repository, "query_staff_case_settlement", lambda *_: StaffSettlementFacts((), roster_known=True))
    monkeypatch.setattr(repository, "_has_client_cash", lambda *_: False)
    monkeypatch.setattr(repository, "_has_cancellation_settlement", lambda *_: False)
    monkeypatch.setattr(repository, "query_case_payment_terms", lambda *_: ClientCasePaymentTerms())
    from subsystems.government_subsidy.reconciliation_register_query import SubsidyReceivableEstimate
    monkeypatch.setattr(repository, "query_case_subsidy_amount", lambda *_: SubsidyReceivableEstimate(None, None))
    monkeypatch.setattr(repository, "query_case_pricing_total", pricing_total)
    monkeypatch.setattr(repository, "_query_evidence", lambda *_: ReconciledSubsidyEvidence())
    monkeypatch.setattr(repository, "MySqlAccountingWorkspaceState", lambda _: SimpleNamespace(
        arrangement=lambda _: CaseArrangement(case_no), subsidy_plan=lambda _: CaseSubsidyPlan(case_no),
    ))

    from contextlib import nullcontext
    monkeypatch.setattr(repository, "select_scheduling_aggregate",
                        lambda *_, **__: {"effective_generation_id": None})
    source = repository.query_case_list_accounting(
        SimpleNamespace(cursor=lambda: nullcontext(None)), case_no, status,
    )
    if status == "洽談中" and estimate is not None:
        assert source.accounting.estimate_stage == "rough"

    assert source.accounting.case_total_ntd == expected


@pytest.mark.parametrize("confirmation,evidence_ambiguous,expected_complete", [
    ("none", False, False),
    ("manual", False, True),
    ("receipt", False, True),
    ("receipt", True, False),
    ("stale_receipt", False, False),
])
def test_case_list_producer_requires_current_formal_scheme_for_covered_collection(
    monkeypatch: pytest.MonkeyPatch, confirmation: str, evidence_ambiguous: bool, expected_complete: bool,
) -> None:
    from types import SimpleNamespace
    from typing import cast
    from pymysql.connections import Connection
    from domains.client_finance.reconciliation import PaymentStage
    from domains.finance_import.statement_archive import CaseArrangement, CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent
    from infrastructure.mysql import case_list_accounting_repository as repository
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms

    case_no = "synthetic-list-case"
    covered = ClientAccountingItem(
        "deposit", "receivable", "", "", 300, 200, True, "1", None,
        payment_stage="deposit", subsidy_covered_ntd=100,
    )
    plan = CaseSubsidyPlan(case_no)
    if confirmation != "none":
        source = "manual" if confirmation == "manual" else "receipt"
        plan = CaseSubsidyPlan(case_no, 1, (SubsidyPlanEvent(
            1, "split", "operator", "2026-12-01", source,
            receipt_identity="client:2" if confirmation == "stale_receipt" else "client:1",
        ),))
    monkeypatch.setattr(repository, "_query_client_items", lambda *_: (covered,))
    monkeypatch.setattr(repository, "_query_staff_total", lambda *_: (300, "甲、乙", False))
    from subsystems.finance_import.staff_case_settlement import StaffSettlementFacts
    monkeypatch.setattr(repository, "query_staff_case_settlement", lambda *_: StaffSettlementFacts((), roster_known=True))
    monkeypatch.setattr(repository, "_has_client_cash", lambda *_: True)
    monkeypatch.setattr(repository, "query_case_payment_terms", lambda *_: ClientCasePaymentTerms(
        zero_stages=frozenset({PaymentStage.FIRST, PaymentStage.SECOND}),
    ))
    from subsystems.government_subsidy.reconciliation_register_query import SubsidyReceivableEstimate
    monkeypatch.setattr(repository, "query_case_subsidy_amount", lambda *_: SubsidyReceivableEstimate(100, None))
    monkeypatch.setattr(repository, "query_case_pricing_total", lambda *_, **__: 300)
    monkeypatch.setattr(repository, "_query_evidence", lambda *_: ReconciledSubsidyEvidence(
        (("client:1", 200),), ambiguous=evidence_ambiguous,
    ))
    monkeypatch.setattr(repository, "MySqlAccountingWorkspaceState", lambda _: SimpleNamespace(
        arrangement=lambda _: CaseArrangement(case_no), subsidy_plan=lambda _: plan,
    ))

    monkeypatch.setattr(repository, "query_subsidy_coverage_pending_reason", lambda *_: None)
    result = repository.query_case_list_accounting(cast(Connection, object()), case_no, "訂單完成")

    assert result.staff_parties == "甲、乙"
    assert result.accounting.case_total_ntd == 300
    assert result.accounting.collection_progress.stage == "scheme"
    assert result.accounting.ongoing_completed is expected_complete


def test_case_list_owner_aggregate_keeps_historical_cash_separate_from_noncash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import cast
    from pymysql.connections import Connection as MySqlConnection
    from infrastructure.mysql import case_list_accounting_repository as repository

    statements: list[tuple[str, tuple[str, ...]]] = []

    class Cursor:
        def __enter__(self) -> "Cursor":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def execute(self, sql: str, params: tuple[str, ...]) -> None:
            statements.append((sql, params))

        def fetchall(self) -> tuple[dict[str, object], ...]:
            if len(statements) == 2:
                return ()
            return ({
                "obligation_identity": "historical-first", "obligation_type": "first",
                "direction": "receivable_from_client", "due_date": None, "status": "open",
                "amount_due_ntd": 100, "after_amount_ntd": 150, "allocated_ntd": 30,
                "allocation_count": 1, "recognized_ntd": 20, "overage_ntd": 10,
                "confirmation_kind": "paid", "amount_snapshot_ntd": 100, "historical_event": 1,
            },)

    class Connection:
        def cursor(self) -> Cursor:
            return Cursor()

    monkeypatch.setattr(repository, "load_case_obligation_balances", lambda *_: ())
    [item] = repository._query_client_items(cast(MySqlConnection, Connection()), "synthetic-list-case")

    assert (item.expected_ntd, item.actual_ntd, item.recognized_ntd, item.remaining_ntd) == (150, 140, 20, 0)
    assert item.payment_evidence == "historical_paid"
    assert all(sql.startswith("SELECT") and "FOR UPDATE" not in sql for sql, _ in statements)
    assert "WHERE l.case_no=%s AND" in statements[0][0]
    assert statements[0][1] == ("synthetic-list-case", "synthetic-list-case")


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
        def prior_receivable_cases(self, before): return tuple(items)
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


def test_monthly_projects_complete_staff_portions_by_due_month_and_keeps_undated_outside_months():
    from dataclasses import replace
    from datetime import date
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem, StaffFundingPortion

    query, today = _monthly_query()
    original_query = query.case_query
    funded = StaffAccountingItem("payroll:1", "payable", "薪資", "staff", 48000, 10000, True, "1",
        "2026-09-15", staff_id=7, staff_union_no="E007", funding_portions=(
            StaffFundingPortion("client", 36000, date(2026, 9, 15), 10000, 26000),
            StaffFundingPortion("subsidy", 12000, date(2026, 10, 15), 0, 12000),
        ))
    undated = replace(funded, identity="payroll:2", expected_ntd=2000, actual_ntd=0,
        due_date=None, funding_portions=())
    refund = ClientAccountingItem("refund:2", "payable", "退款", "client", 3000, 0, False, "1",
        "2026-10-15", obligation_type="subsidy_return")

    def case_query(case_no):
        result = original_query(case_no)
        return replace(result, staff_items=(funded, undated), client_items=(refund,)) if case_no == "S2" else result

    query.case_query = case_query
    september, october = query.query("2026-09", "2026-10", "subsidy", today=today).rows
    assert (september.expected_out_ntd, september.paid_ntd, september.remaining_out_ntd) == (36000, 10000, 26000)
    assert (september.sinopac_out_ntd, september.taishin_out_ntd) == (26000, 0)
    assert (october.expected_out_ntd, october.remaining_out_ntd, october.taishin_out_ntd) == (15000, 15000, 15000)
    assert october.cash_in_ntd == 100000 and october.cash_out_ntd == 0
    october_only = query.query("2026-10", "2026-10", "subsidy", today=today)
    assert {item.identity for item in october_only.rows[0].items} == {"payroll:1:portion:subsidy", "refund:2"}
    assert {row.identity: (row.staff_id, row.staff_union_no) for row in october.items} == {
        "payroll:1:portion:subsidy": (7, "E007"), "refund:2": (None, None),
    }
    assert october_only.undated_items[0].staff_union_no == "E007"
    assert october_only.undated_payable_ntd == 2000
    assert [(item.identity, item.due_date) for item in october_only.undated_items] == [("payroll:2", None)]


def test_monthly_undated_payables_include_only_positive_remaining_balances():
    from dataclasses import replace
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem

    query, today = _monthly_query()
    original_query = query.case_query
    unpaid = StaffAccountingItem("unpaid-without-date", "payable", "薪資", "staff", 2000, 0, False, "1", None)
    paid = replace(unpaid, identity="paid-without-date", expected_ntd=5000, actual_ntd=5000, has_payment=True)

    def case_query(case_no):
        case = original_query(case_no)
        return replace(case, client_items=(), staff_items=(paid, unpaid)) if case_no == "S2" else case

    query.case_query = case_query
    report = query.query("2026-09", "2026-10", "subsidy", today=today)
    assert report.undated_payable_ntd == 2000
    assert report.undated_item_count == 1
    assert [(item.identity, item.remaining_ntd) for item in report.undated_items] == [("unpaid-without-date", 2000)]
    assert all(row.remaining_out_ntd == 0 for row in report.rows)


def test_monthly_does_not_guess_bank_or_split_when_staff_portions_do_not_reconcile():
    from dataclasses import replace
    from datetime import date
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem, StaffFundingPortion

    query, today = _monthly_query()
    original_query = query.case_query
    original = StaffAccountingItem("payroll:1", "payable", "薪資", "staff", 48000, 10000, True, "1",
        "2026-10-15", funding_portions=(
            StaffFundingPortion("client", 36000, date(2026, 10, 15), 0, 36000),
            StaffFundingPortion("subsidy", 12000, date(2026, 11, 15), 0, 12000),
        ))
    query.case_query = lambda case_no: replace(original_query(case_no), client_items=(), staff_items=(original,)) \
        if case_no == "S2" else original_query(case_no)
    report = query.query("2026-10", "2026-11", "subsidy", today=today)
    row = report.rows[0]
    assert [(item.identity, item.payout_account) for item in row.items] == [("payroll:1", None)]
    assert row.remaining_out_ntd == 38000 and row.sinopac_out_ntd == row.taishin_out_ntd == 0
    assert report.rows[1].expected_out_ntd == 0


@pytest.mark.parametrize("case_no,full_subsidy,subsidy,account", [
    pytest.param("S2", True, 2800, None, id="full-subsidy-with-unallocated-holiday-premium"),
    pytest.param("S2", False, None, None, id="unknown-funding"),
    pytest.param("S2", False, 0, "sinopac", id="formal-zero-subsidy"),
    pytest.param("N1", False, None, "sinopac", id="non-citizen-policy"),
])
def test_monthly_staff_root_without_portions_uses_only_proven_payout_bank(
    case_no, full_subsidy, subsidy, account,
):
    from dataclasses import replace
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem

    query, today = _monthly_query()
    original_query = query.case_query
    dated = StaffAccountingItem("payroll:holiday", "payable", "薪資", "staff", 5600, 0, False,
                                "1", "2026-10-15")
    undated = replace(dated, identity="payroll:undated", due_date=None)

    def case_query(number):
        case = original_query(number)
        return replace(case, client_items=(), staff_items=(dated, undated), full_subsidy=full_subsidy,
            subsidy_ntd=subsidy, unallocated_service_difference_ntd=2800 if full_subsidy else None
        ) if number == case_no else case

    query.case_query = case_query
    category = "non_citizen" if case_no == "N1" else "subsidy"
    report = query.query("2026-10", "2026-10", category, today=today)
    row = report.rows[0]
    assert [(item.identity, item.payout_account) for item in row.items if item.direction == "payable"] == [
        ("payroll:holiday", account),
    ]
    assert (row.remaining_out_ntd, row.sinopac_out_ntd, row.taishin_out_ntd) == (
        5600, 5600 if account == "sinopac" else 0, 0,
    )
    assert (row.cash_in_ntd, row.cash_out_ntd) == (500 if case_no == "N1" else 100000, 0)
    assert report.undated_payable_ntd == 5600


@pytest.mark.parametrize("payroll_total,pending_difference,expected_reason", [
    pytest.param(5600, 2800, "服務差額尚未分配，正式補助金額不變；請核對是否為國定假日加給。",
                 id="matching-approved-totals-with-unallocated-funding"),
    pytest.param(5600, None, "正式客戶計價與月嫂應收來源互相矛盾，請由原帳務流程核對。",
                 id="no-unallocated-funding-evidence"),
    pytest.param(6000, 2800, "正式客戶計價與月嫂應收來源互相矛盾，請由原帳務流程核對。",
                 id="unexpected-payroll-mismatch"),
    pytest.param(2800, None, None, id="regular-full-subsidy"),
])
def test_full_subsidy_handoff_preserves_unallocated_difference_without_increasing_subsidy(
    monkeypatch, payroll_total, pending_difference, expected_reason,
):
    from dataclasses import replace
    from decimal import Decimal
    from types import SimpleNamespace
    from infrastructure.mysql import accounting_workspace_repository as repository
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem

    query, _ = _monthly_query()
    gross_total = 2800 if payroll_total == 2800 else 5600
    staff = StaffAccountingItem("payroll:holiday", "payable", "薪資", "staff",
                               payroll_total, 0, False, "1", "2026-10-15")
    case = replace(query.case_query("S2"), client_items=(), staff_items=(staff,), full_subsidy=True,
        full_subsidy_eligibility=True, customer_amount_ntd=0, subsidy_ntd=2800,
        staff_receivable_ntd=payroll_total, scheme_case_total_ntd=gross_total,
        unallocated_service_difference_ntd=pending_difference,
        funding=ClientCaseFunding("S2", "補助市民", Decimal(8), Decimal(40), 2800, floor_fee_ntd=0))

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, args):
            assert sql.startswith("SELECT") and args == ("S2",)
        def fetchone(self): return {"status": "訂單完成", "has_customer_subsidy_payable": False}

    connection = SimpleNamespace(cursor=Cursor)
    monkeypatch.setattr(repository, "build_accounting_workspace",
        lambda *_args, **_kwargs: SimpleNamespace(query=lambda _: case))
    result = repository.query_subsidy_payable_handoff(connection, "S2", proposed_scheme="split")
    assert result.confirmed and result.service_completed and result.full_subsidy
    assert result.subsidy_ntd == 2800
    assert result.staff_subsidy_reason == expected_reason
    if expected_reason:
        from infrastructure.mysql.accounts_payable_export_sources import _staff_payment_route
        export = _staff_payment_route({"export_amount_ntd": payroll_total}, result)
        assert export["payout_status"] == "anomaly" and export["funding_reason"] == expected_reason


def test_monthly_reporting_candidates_include_installment_due_date_even_when_parent_is_outside():
    from datetime import date
    from unittest.mock import MagicMock
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource

    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [{"case_no": "cross-month"}]
    assert MySqlMonthlyAccountingSource(connection).reporting_cases(date(2026, 10, 1), date(2026, 10, 1)) == ("cross-month",)
    sql, params = cursor.execute.call_args.args
    assert "JOIN staff_obligations o ON o.obligation_identity=part.obligation_identity" in sql
    assert "part.due_date BETWEEN %s AND %s OR part.due_date IS NULL" in sql
    assert params == (date(2026, 10, 1), date(2026, 10, 31)) * 3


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
    assert (report.rows[0].cash_in_ntd, report.rows[0].cash_out_ntd) == (0, 0)
    assert report.rows[0].cash_by_flow == dict.fromkeys(("C", "G", "PS", "PT", "RS", "RT"), 0)
    assert report.rows[1].cash_in_ntd is None and report.rows[1].cash_out_ntd is None
    assert not report.rows[1].bank_facts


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
        assert response.status_code == 200
        rows = response.json()['data']['rows']
        assert rows[0]['cash_in_ntd'] == 0 and rows[1]['cash_in_ntd'] is None
        assert client.get('/accounting/monthly/export',params={**params,'basis':'due'}).status_code==200
        assert client.get('/accounting/monthly/export',params={**params,'basis':'cash'}).status_code==503



def test_monthly_mixed_recognition_keeps_clean_month_without_splitting_mixed_month():
    from datetime import date
    from subsystems.finance_import.monthly_accounting import AccountingRecognition

    query, _ = _monthly_query()
    query.source.recognitions = lambda *_: (
        AccountingRecognition("clean:1", ("S1",), "loss", 99, "2026-10-02"),
        AccountingRecognition("same-month:1", ("S1",), "loss", 100, "2026-11-01"),
        AccountingRecognition("mixed:1", ("S1", "H1"), "loss", 101, "2026-11-02"),
    )
    report = query.query("2026-10", "2026-11", "all", today=date(2026, 11, 30))
    assert report.recognition_unavailable_reason == "mixed_accounting_recognition_scope"
    assert [(event.identity, event.amount_ntd) for event in report.recognitions] == [("clean:1", 99)]


def test_all_month_receivables_use_supported_mysql_date_lower_bound():
    from datetime import date

    query, _ = _monthly_query()
    reporting_cases = query.source.reporting_cases
    bounds = []

    def record_reporting_range(start, end):
        bounds.append((start, end))
        return reporting_cases(start, end)

    query.source.reporting_cases = record_reporting_range
    assert {item.identity for item in query.receivables(None, "all").items} == {"s1", "n1"}
    assert bounds == [(date(1000, 1, 1), date(9999, 12, 1))]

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
    from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms
    app = AccountingWorkspace(state, lambda *_args, **_: ((item,), ()), lambda *_args, **_: ((), ()),
                              payment_terms=lambda _case: ClientCasePaymentTerms(historical_stages=True))
    with pytest.raises(AccountingConflict): app.mark_historical("H1", "無法還原原因", {"old":"stale"}, "other", "actor")
    assert state.marked is None
    marker = app.mark_historical("H1", "無法還原原因", {"old":"v1"}, "same-command", "actor")
    assert app.mark_historical("H1", "無法還原原因", {"old":"v1"}, "same-command", "actor") == marker
    assert (item.expected_ntd, item.actual_ntd, item.remaining_ntd) == (10000, 9900, 100)
    assert (marker.amounts[0].expected_ntd, marker.amounts[0].actual_ntd, marker.amounts[0].remaining_ntd) == (10000, 9900, 100)
    with pytest.raises(AccountingConflict): app.mark_historical("H1", "不同原因", {"old":"v1"}, "same-command", "actor")


def test_historical_marker_rejects_non_historical_and_bank_backed_cases():
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientAccountingTransaction, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace, AccountingConflict
    item = ClientAccountingItem("old", "receivable", "歷史款", "client", 10000, 0, False, "v1", "2026-10-20")
    class State:
        def case_client(self, _): return "client"
        def dismissed(self, *_args, **_kwargs): return {}
        def marker(self, _): return None
        def marker_command(self, _key): return None
        def begin(self): pass
        def commit(self): pass
        def rollback(self): pass
        def mark(self, *_args): raise AssertionError("must not mark")
    non_historical = AccountingWorkspace(State(), lambda *_a, **_k: ((item,), ()), lambda *_a, **_k: ((), ()),
                                         payment_terms=lambda _case: ClientCasePaymentTerms(historical_stages=False))
    with pytest.raises(ValueError, match="historical_accounting_ineligible_order_status"):
        non_historical.mark_historical(
            "H1", "原因", {"old": "v1"}, "k1", "actor", allow_existing_bank_evidence=True,
        )
    banked = AccountingWorkspace(State(), lambda *_a, **_k: ((item,), (ClientAccountingTransaction("tx", "old", "2026-10-01", "receipt", 10000, "sinopac"),)),
                                 lambda *_a, **_k: ((), ()),
                                 payment_terms=lambda _case: ClientCasePaymentTerms(historical_stages=True))
    with pytest.raises(AccountingConflict, match="historical_accounting_has_bank_transactions"):
        banked.mark_historical("H1", "原因", {"old": "v1"}, "k2", "actor")


@pytest.mark.parametrize(
    "root,banked,allow_evidence,reason,expected",
    [
        (False, True, True, None, 403),
        (True, False, None, None, 200),
        (True, True, None, None, 409),
        (True, True, False, "", 409),
        (True, True, True, "", 200),
        (True, True, "true", "", 422),
    ],
)
def test_historical_marker_route_requires_root_and_explicit_opt_in_for_bank_evidence(
    root: bool, banked: bool, allow_evidence: bool | str | None, reason: str | None, expected: int,
) -> None:
    from unittest.mock import MagicMock
    from api.dependencies.admin_auth import AdminPrincipal, require_admin
    from api.dependencies.finance_import import get_accounting_workspace
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource
    from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import (
        AccountingStatePort, AccountingWorkspace, HistoricalAccountingAmount, HistoricalAccountingMarker,
    )

    state = MagicMock(spec=AccountingStatePort)
    state.case_client.return_value = "合成客戶"
    state.dismissed.return_value = {}
    state.marker.return_value = None
    state.marker_command.return_value = None

    def save_marker(
        case_no: str, reason: str, actor: str, _versions: dict[str, str], _key: str,
        amounts: tuple[HistoricalAccountingAmount, ...],
    ) -> None:
        state.marker.return_value = HistoricalAccountingMarker(case_no, reason, actor, "2026-11-02", amounts)

    state.mark.side_effect = save_marker
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [{
        "id": 101, "transaction_date": "2026-10-01", "direction": "incoming",
        "credit": 10000, "debit": 0, "case_no": "H1", "format_id": "taishin", "government_proof": True,
    }] if banked else []
    application = AccountingWorkspace(
        state, lambda *_args, **_kwargs: ((), ()), lambda *_args, **_kwargs: ((), ()),
        bank=MySqlMonthlyAccountingSource(connection).case_bank_facts,
        payment_terms=lambda _case: ClientCasePaymentTerms(historical_stages=True),
    )
    principal = AdminPrincipal(
        id=1, username="root" if root else "admin", display_name="測試", role="admin", is_root=root, enabled=True,
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: principal
    app.dependency_overrides[get_accounting_workspace] = lambda: application
    body: dict[str, object] = {"source_versions": {}, "confirmed_unverifiable": True}
    if reason is not None:
        body["reason"] = reason
    if allow_evidence is not None:
        body["allow_existing_bank_evidence"] = allow_evidence
    with TestClient(app) as client:
        response = client.post("/cases/H1/accounting/historical-marker", json=body, headers={"Idempotency-Key": "k-root"})

    assert response.status_code == expected
    if expected == 200:
        state.mark.assert_called_once()
        state.commit.assert_called_once()
        assert response.json()["data"]["reason"] == ""
    else:
        state.mark.assert_not_called()
        state.commit.assert_not_called()
    if expected == 409:
        error = response.json()["detail"]["error"]
        assert error["category"] == "conflict"
        assert error["code"] == "historical_accounting_has_bank_transactions"
        state.rollback.assert_called_once()


def test_historical_marker_route_accepts_omitted_reason_and_stores_empty_string():
    from unittest.mock import MagicMock

    from api.dependencies.admin_auth import AdminPrincipal, require_admin
    from api.dependencies.finance_import import get_accounting_workspace
    from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import (
        AccountingStatePort,
        AccountingWorkspace,
        HistoricalAccountingAmount,
        HistoricalAccountingMarker,
    )
    state = MagicMock(spec=AccountingStatePort)
    state.case_client.return_value = "合成客戶"
    state.dismissed.return_value = {}
    state.marker.return_value = None
    state.marker_command.return_value = None

    def save_marker(
        case_no: str, reason: str, actor: str, _versions: dict[str, str], _key: str,
        amounts: tuple[HistoricalAccountingAmount, ...],
    ) -> None:
        state.marker.return_value = HistoricalAccountingMarker(case_no, reason, actor, "2026-11-02", amounts)

    state.mark.side_effect = save_marker
    application = AccountingWorkspace(
        state, lambda *_args, **_kwargs: ((), ()), lambda *_args, **_kwargs: ((), ()),
        bank=lambda _case: (),
        payment_terms=lambda _case: ClientCasePaymentTerms(historical_stages=True),
    )
    principal = AdminPrincipal(
        id=1, username="root", display_name="測試", role="admin", is_root=True, enabled=True,
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: principal
    app.dependency_overrides[get_accounting_workspace] = lambda: application
    with TestClient(app) as client:
        response = client.post("/cases/H1/accounting/historical-marker",
                               json={"source_versions": {}, "confirmed_unverifiable": True},
                               headers={"Idempotency-Key": "k-blank-reason"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["reason"] == ""
    state.mark.assert_called_once()
    assert state.mark.call_args.args[1] == ""


def test_historical_marker_post_requires_root_and_case_list_excludes_marked_from_ongoing():
    from subsystems.finance_import.case_list_query import CaseListAccounting, CaseListFact, CaseListFilter, _is_match
    from datetime import date
    fact = CaseListFact("H1", True, True, False, "deposit", True, date(2026, 10, 20), historical_marked=True)
    assert _is_match(fact, CaseListFilter("ongoing", None, "all", date(2026, 10, 1))) is False
    assert _is_match(fact, CaseListFilter("all", None, "all", date(2026, 10, 1))) is True
    accounting = CaseListAccounting(0, None, False, historical_marked=True, historical_marker_reason="查無佐證")
    assert accounting.historical_marked is True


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
        report = response.json()["data"]
        assert report["rows"][1]["cash_in_ntd"] == 100000
        assert report["rows"][1]["sinopac_out_ntd"] == report["rows"][1]["taishin_out_ntd"] == 0
        assert report["undated_payable_ntd"] == 2000
        assert [(item["identity"], item["due_date"]) for item in report["undated_items"]] == [("s2", None)]
        due = client.get("/accounting/monthly/export?start_month=2026-09&end_month=2026-10&category=subsidy")
        assert due.status_code == 200
        book = load_workbook(BytesIO(due.content), data_only=True)
        assert book.sheetnames == ["應付明細（出）", "應收明細（入）", "月度摘要"]
        rows = report["rows"]
        for sheet_name, direction, first_money, keys in (
            ("應付明細（出）", "payable", 8, ("expected_out_ntd", "paid_ntd", "other_out_ntd", "remaining_out_ntd")),
            ("應收明細（入）", "receivable", 6, ("expected_in_ntd", "received_ntd", "other_in_ntd", "remaining_in_ntd")),
        ):
            exported = list(book[sheet_name].values)
            expected_items = [item for row in rows for item in row["items"] if item["direction"] == direction]
            assert len(exported[1:-1]) == len(expected_items)
            total = tuple(sum(row[key] for row in rows) for key in keys)
            assert exported[-1][first_money:first_money + 4] == total
            assert tuple(sum(detail[first_money + index] for detail in exported[1:-1])
                         for index in range(4)) == total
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
    assert result.scheme == 'unknown'
    assert result.scheme_pending_reason == 'full_subsidy_scheme_required'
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
    assert projected['full_subsidy'] is True and projected['scheme'] == 'unknown'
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
    ('補助市民', None, None, True, True, None),
    ('原民', None, 79, True, True, None),
    ('原住民', None, 81, True, False, None),
    (None, None, None, True, None, 'historical_client_identity_missing'),
    ('一般市民', None, None, True, False, None),
    ('補助市民', 120, None, False, True, 'historical_client_finance_source_missing'),
])
def test_historical_terms_use_effective_case_limit_and_adopted_uncapped_volume(
        monkeypatch, identity, cap, adopted_hours, has_account, expected, reason):
    from datetime import date
    from decimal import Decimal
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from infrastructure.mysql.client_payments_query_repository import query_case_payment_terms
    from infrastructure.mysql import order_terms_read_model, pricing_configuration_repository

    order = dict(case_no='114000001', pricing_policy_id=1 if cap is not None else None,
                 status='歷史訂單－服務完成', actual_end_date=date(2025, 6, 20),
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
            assert sql.startswith('SELECT') and params == ('114000001',)
            if 'FROM historical_service_day_projections' in sql:
                self.row = ({'total_actual_service_hours': adopted_hours,
                             'total_actual_service_days': 16, 'historical_floor_fee_ntd': 0}
                            if adopted_hours is not None else None)
            elif 'FROM historical_order_adoption_receipts' in sql:
                self.row = {'id': 1}
            elif 'FROM client_finance_accounts' in sql:
                self.row = {'aggregate_version': 0} if has_account else None
            elif 'FROM client_ledger_entries' in sql:
                self.row = {'entry_count': 0}
            elif 'FROM client_payment_terms' in sql:
                self.row = {'client_hourly_rate_ntd': 350}
            elif 'FROM finance_import_rows fir' in sql:
                self.rows = ()
            else:
                assert 'FROM historical_client_payment_projections' in sql
                self.rows = ()
        def fetchone(self): return self.row
        def fetchall(self): return self.rows

    class Connection:
        def cursor(self): return Cursor()

    terms = query_case_payment_terms(Connection(), '114000001')
    assert terms.full_subsidy_eligibility is expected
    assert terms.historical_stages and not terms.zero_stages
    if reason:
        assert reason in terms.pending_reasons
    else:
        assert not terms.pending_reasons
    if terms.funding is not None:
        assert terms.funding.service_hours == Decimal(adopted_hours if adopted_hours is not None else 80)
        assert terms.funding.subsidy_limit == Decimal(cap if cap is not None else 120 if identity == '補助市民' else 80)
    if cap is None and expected is True:
        from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
        from subsystems.finance_import.case_list_accounting import resolve_case_collection
        assert terms.funding is not None
        from subsystems.government_subsidy.reconciliation_register_query import project_receivable_estimate
        total = terms.funding.total_ntd
        subsidy = project_receivable_estimate({
            "order_status": order["status"], "identity_status": identity,
            "service_days": order["service_days"], "service_hours_per_day": order["service_hours_per_day"],
            "historical_actual_service_hours": adopted_hours,
            "historical_actual_service_days": 16 if adopted_hours is not None else None,
            "floor_fee": order["floor_fee"], "historical_floor_fee_ntd": 0,
            "payroll_hourly_rate_ntd": 350,
        }, require_frozen_rate=True)
        assert subsidy.unavailable_reason is None and subsidy.amount_ntd == total
        result = resolve_case_collection(
            (), terms, has_client_cash=False, staff_total=total, subsidy=subsidy.amount_ntd, gross_total=total,
            evidence=ReconciledSubsidyEvidence(), arrangement=None, plan=None,
        )
        assert total == terms.funding.service_hours * 350
        assert result.full_subsidy and result.customer_amount == 0
        assert result.scheme_reason == 'full_subsidy_scheme_required'
        assert not result.ongoing_completed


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



@pytest.mark.parametrize("bank,direction,proof,flow", [
    ("sinopac", "outgoing", "receipt", "C"),
    ("sinopac", "incoming", "refund", "RS"),
    ("taishin", "incoming", "subsidy_return", "RT"),
])
def test_monthly_cash_classifies_formal_opposite_direction_reversal_without_double_count(bank, direction, proof, flow):
    from datetime import date
    from unittest.mock import MagicMock
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource

    query, today = _monthly_query()
    is_incoming = direction == "incoming"
    row = {
        "id": 85, "transaction_date": "2026-10-14", "direction": direction, "format_id": bank,
        "credit": 50 if is_incoming else 0, "debit": 0 if is_incoming else 50, "case_no": "S1",
        f"{proof}_reversal_proof": True,
    }
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [row]
    source = MySqlMonthlyAccountingSource(connection)
    query.source.bank_facts = source.bank_facts
    october = query.query("2026-09", "2026-10", "subsidy", today=today).rows[1]
    assert october.cash_by_flow[flow] == -50
    assert (october.cash_in_ntd, october.cash_out_ntd) == ((50, 0) if is_incoming else (0, 50))
    assert len(october.bank_facts) == 1 and october.bank_facts[0].amount_ntd == 50
    assert MySqlMonthlyAccountingSource._facts((row,))[0].cash_flow is None
    wrong_direction = {**row, "direction": "outgoing" if is_incoming else "incoming"}
    cursor.fetchall.return_value = [wrong_direction]
    assert source.bank_facts(date(2026, 10, 1), date(2026, 10, 1))[0].cash_flow is None
    conflicting = {**row, "staff_proof": True}
    cursor.fetchall.return_value = [conflicting]
    assert source.bank_facts(date(2026, 10, 1), date(2026, 10, 1))[0].cash_flow is None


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


def test_direct_arrangement_accepts_blank_reason_and_stores_empty_string():
    query, state = _direct_arrangement_workspace()
    result = query.confirm_arrangement('DIRECT', 'confirm_direct', '', 0, 'blank-reason-command', 'admin:1')
    assert result.applied_version == 1
    events = state.arrangement('DIRECT').events
    assert [(e.version, e.action, e.actor, e.reason) for e in events] == [(1, 'confirm_direct', 'admin:1', '')]
    assert query.confirm_arrangement('DIRECT', 'confirm_direct', '   ', 0, 'blank-reason-command', 'admin:1') == result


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
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace, StoredSubsidyPlanCommand
    class PlanState:
        def __init__(self): self.events=[];self.commands={};self.commits=0;self.rollbacks=0
        def begin(self): pass
        def lock_arrangement_case(self,case):
            if case!='PLAN-CASE': raise LookupError('accounting_case_not_found')
        def case_client(self,case): self.lock_arrangement_case(case);return 'Synthetic'
        def subsidy_plan(self,case): return CaseSubsidyPlan(case,len(self.events),tuple(self.events))
        def subsidy_plan_command(self,key): return self.commands.get(key)
        def append_subsidy_plan(self,case,version,scheme,actor,key,*,preview=None):
            self.commands[key]=StoredSubsidyPlanCommand(
                (case,version-1,scheme,actor), preview.manual_adjustment_reminder if preview else None,
            )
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


@pytest.mark.parametrize(("scheme", "legacy_direct"), [
    ("advance", False), ("advance", True), ("split", False), ("direct", False), ("direct", True),
])
def test_full_subsidy_manual_plan_validates_preview_and_apply(monkeypatch, scheme, legacy_direct):
    from infrastructure.mysql import client_subsidy_obligation_writer
    # This port fixture models no persistent client-finance account.
    monkeypatch.setattr(client_subsidy_obligation_writer, "lock_subsidy_coverage_account", lambda *_: False)

    from contextlib import nullcontext
    from decimal import Decimal
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import Mock
    from domains.finance_import.statement_archive import ArrangementEvent, CaseArrangement
    from infrastructure.mysql import accounting_workspace_repository, payroll_installments, subsidy_confirmation_repository
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import ArrangementNotReady

    state, workspace = _plan_workspace()
    terms = ClientCasePaymentTerms(
        ClientCaseFunding("PLAN-CASE", "原住民", Decimal(80), Decimal(80), 28000),
        historical_stages=True,
    )
    workspace.client = workspace.staff = lambda *a, **kw: ((), ())
    state.dismissed = lambda *a, **kw: {}
    workspace.payment_terms = lambda _: terms
    workspace.plan = state.subsidy_plan
    if legacy_direct:
        workspace.bank = lambda _: ()
        state.arrangement = lambda case_no: CaseArrangement(case_no, 1, (
            ArrangementEvent(1, 'confirm_direct', 'legacy arrangement', 'admin:1', '2026-11-05T00:00:00+00:00'),
        ))
        state.marker = lambda _: None
    cursor = Mock()
    cursor.fetchone.return_value = {"status": "服務中", "has_customer_subsidy_payable": False}
    connection = SimpleNamespace(cursor=lambda: nullcontext(cursor))
    monkeypatch.setattr(accounting_workspace_repository, "build_accounting_workspace", lambda *a, **kw: workspace)
    monkeypatch.setattr(payroll_installments, "query_subsidy_completion_date", lambda *a, **kw: None)
    monkeypatch.setattr(subsidy_confirmation_repository, "_subsidy_plan_freeze_state", lambda *a, **kw: False)
    workspace.subsidy_plan_preview = partial(subsidy_confirmation_repository.preview_manual_subsidy_plan, connection)
    workspace.subsidy_plan_apply = partial(subsidy_confirmation_repository.apply_manual_subsidy_plan, connection)

    preview = workspace.preview_subsidy_plan("PLAN-CASE", scheme, 0)
    if scheme == "advance":
        assert preview.blocker == "full_subsidy_advance_not_allowed"
        decision = accounting_workspace_repository.query_subsidy_payable_handoff(
            connection, "PLAN-CASE", proposed_scheme=scheme,
        )
        assert "人工補助歸屬矛盾" in decision.staff_subsidy_reason
        with pytest.raises(ArrangementNotReady, match=preview.blocker):
            workspace.save_subsidy_plan("PLAN-CASE", scheme, 0, "operation", "admin:1", preview.fingerprint.value)
        assert not state.events and state.rollbacks == 1
    else:
        assert preview.blocker is None
        workspace.save_subsidy_plan("PLAN-CASE", scheme, 0, "operation", "admin:1", preview.fingerprint.value)
        detail = workspace.query("PLAN-CASE")
        assert detail.scheme == scheme
        assert detail.ongoing_completed is (scheme == "direct")
        assert detail.scheme_pending_reason is None and state.commits == 1
        assert workspace.subsidy_plan_history("PLAN-CASE").selected_scheme == scheme
        if scheme == "direct":
            decision = accounting_workspace_repository.query_subsidy_payable_handoff(connection, "PLAN-CASE")
            assert decision.confirmed and decision.scheme == "direct"
            assert decision.staff_subsidy_reason == "本案補助由政府直撥月嫂，請核對政府給付紀錄。"
            assert not preview.payables


@pytest.mark.parametrize("allocation", ["missing", "mismatched", "allocated", "fully_funded", "primary", "primary_without_capacity"])
def test_manual_split_validates_each_staff_allocation_with_mock_db(monkeypatch, allocation):
    from infrastructure.mysql import client_subsidy_obligation_writer
    # This port fixture models no persistent client-finance account.
    monkeypatch.setattr(client_subsidy_obligation_writer, "lock_subsidy_coverage_account", lambda *_: False)

    from contextlib import nullcontext
    from datetime import date
    from functools import partial
    from types import SimpleNamespace

    from infrastructure.mysql import accounting_workspace_repository, client_difference_repository, subsidy_confirmation_repository
    from infrastructure.mysql.subsidy_confirmation_repository import apply_manual_subsidy_plan, preview_manual_subsidy_plan
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem

    full = allocation == "fully_funded"
    paid = 2000 if allocation == "allocated" else 0
    staff_items = (
        StaffAccountingItem("staff:first", "payable", "service_pay", "First", 18000, 0, False, "1", "2026-10-15"),
        StaffAccountingItem("staff:second", "payable", "service_pay", "Second", 12000, paid, bool(paid), "2", "2026-10-15"),
    )
    case = SimpleNamespace(
        case_no="PLAN-CASE", full_subsidy_eligibility=full, full_subsidy=full, staff_receivable_ntd=30000,
        subsidy_ntd=30000 if full else 13000 if allocation == "primary_without_capacity" else 12000, reconciled_subsidy_evidence=None,
        staff_items=staff_items, client_items=(),
    )
    first_share = 6000 if allocation == "mismatched" else 7000
    dates = {"client": date(2026, 10, 15), "subsidy": date(2026, 11, 17)}
    existing = {
        item.identity: tuple({
            "funding_kind": kind, "amount_ntd": amount, "due_date": dates[kind],
        } for kind, amount in (("client", item.expected_ntd - share), ("subsidy", share)))
        for item, share in zip(staff_items, (first_share, 5000), strict=True)
    } if allocation in {"allocated", "mismatched"} else {}
    before = dict(existing)

    class Cursor:
        def execute(self, sql, params):
            identity = params[0]
            if "AS completed_on" in sql:
                self.rows = ({"completed_on": date(2026, 9, 10)},)
            elif "FROM staff_obligations o WHERE o.case_no" in sql:
                self.rows = tuple({
                    "obligation_identity": item.identity, "due_date": dates["client"],
                    "has_installments": item.identity in existing,
                } for item in staff_items)
            elif "AS effective_total" in sql:
                self.rows = ({"effective_total": next(item.expected_ntd for item in staff_items if item.identity == identity)},)
            elif "AS service_days" in sql:
                self.rows = (
                    {"obligation_identity": "staff:first", "staff_id": 1, "service_days": 10, "service_hours": 40},
                    {"obligation_identity": "staff:second", "staff_id": 2, "service_days": 8, "service_hours": 64},
                ) if allocation in {"primary", "primary_without_capacity"} else ()
            elif "FROM staff_obligation_installments" in sql:
                self.rows = existing.get(identity, ())
            elif "FROM staff_payout_obligation_links" in sql:
                self.rows = ({"format_id": "taishin", "settled_ntd": paid},) if identity == "staff:second" else ()
            else:
                raise AssertionError(sql)

        def fetchone(self):
            return self.rows[0]

        def fetchall(self):
            return self.rows

        def executemany(self, sql, values):
            assert sql.startswith("INSERT INTO staff_obligation_installments")
            for identity, kind, amount, due_date in values:
                existing[identity] = (*existing.get(identity, ()), {
                    "funding_kind": kind, "amount_ntd": amount, "due_date": due_date,
                })

    connection = SimpleNamespace(cursor=lambda: nullcontext(Cursor()))
    state, workspace = _plan_workspace()
    monkeypatch.setattr(accounting_workspace_repository, "build_accounting_workspace",
                        lambda *a, **kw: SimpleNamespace(query=lambda *a, **kw: case))
    monkeypatch.setattr(accounting_workspace_repository, "query_subsidy_payable_handoff",
                        lambda *a, **kw: SimpleNamespace(service_completed=True, staff_subsidy_reason=None))
    monkeypatch.setattr(client_difference_repository, "reconcile_refund_at_service_completion", lambda *a, **kw: None)
    monkeypatch.setattr(subsidy_confirmation_repository, "_subsidy_plan_freeze_state", lambda *a, **kw: False)

    # The independent date-sync owner is exercised against disposable MySQL.
    from infrastructure.mysql import accounting_due_date

    def sync_dates(cursor, case_no, *, completed, actor):
        assert isinstance(cursor, Cursor)
        assert case_no == "PLAN-CASE" and completed and actor
        return accounting_due_date.DueDateChanges()

    monkeypatch.setattr(accounting_due_date, "sync_unpaid_case_due_dates", sync_dates)
    workspace.subsidy_plan_preview = partial(preview_manual_subsidy_plan, connection)
    workspace.subsidy_plan_apply = partial(apply_manual_subsidy_plan, connection)

    preview = workspace.preview_subsidy_plan("PLAN-CASE", "split", 0)
    assert existing == before
    if allocation in {"missing", "mismatched", "primary_without_capacity"}:
        if allocation == "missing":
            assert preview.blocker == "staff_subsidy_primary_service_missing"
        elif allocation == "primary_without_capacity":
            assert preview.blocker == "staff_subsidy_primary_capacity_insufficient"
        else:
            assert "指定各自的補助分攤" in preview.blocker
        assert not preview.payables
        return

    assert preview.blocker is None
    assert {p.identity: p.amount_ntd for p in preview.payables if p.recipient == "staff:subsidy"} == (
        {"staff:first": 18000, "staff:second": 12000} if full
        else {"staff:first": 0, "staff:second": 12000} if allocation == "primary"
        else {"staff:first": 7000, "staff:second": 5000}
    )
    workspace.save_subsidy_plan("PLAN-CASE", "split", 0, "operation", "admin:1", preview.fingerprint.value)
    assert state.subsidy_plan("PLAN-CASE").selected_scheme == "split"
    assert {
        (identity, "staff:" + p["funding_kind"], p["amount_ntd"], p["due_date"].isoformat())
        for identity, portions in existing.items() for p in portions
    } == {(p.identity, p.recipient, p.amount_ntd, p.due_date) for p in preview.payables}
    if paid:
        assert existing == before


def test_direct_plan_saves_without_requiring_c_equals_t_and_blocks_subsidy_cash_conflict():
    from domains.staff_payables.subsidy_handoff import SubsidyHandoffFacts, decide_subsidy_handoff

    state, workspace = _plan_workspace()
    saved = workspace.save_subsidy_plan('PLAN-CASE', 'direct', 0, 'operation', 'admin:1')
    assert saved.applied_version == 1
    assert state.events[-1].scheme == 'direct' and state.commits == 1

    # 一般市民未收足 (C < T) 與全額免自備皆放行 direct
    general_unpaid = decide_subsidy_handoff(SubsidyHandoffFacts(
        'direct', 'unknown', False, '訂單完成', 60000, 12000, 60000, 20000, 0, 0, 0, 0, False,
    ))
    assert general_unpaid.scheme == 'direct'
    assert general_unpaid.staff_subsidy_reason is None
    assert general_unpaid.client_subsidy_reason != '政府直付安排與客戶原期款或實收金額不符，請由原帳務流程核對。'

    # 若已有 G / P台 / R台 經手金流，仍須阻擋
    with_gov_cash = decide_subsidy_handoff(SubsidyHandoffFacts(
        'direct', 'unknown', False, '訂單完成', 60000, 12000, 60000, 60000, 0, 0, 0, 12000, False,
    ))
    assert with_gov_cash.client_subsidy_reason == '政府直付安排與工會已經手的補助金流矛盾，請核對原始依據。'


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
    timeline_batches = []
    accounting_sizes = []
    def read_orders(request):
        seen_order_queries.append(request.query_text)
        source = orders if request.query_text is None else tuple(o for o in orders if request.query_text in o.case_no)
        if request.after_case_no is not None:
            source = tuple(o for o in source if o.case_no > request.after_case_no)
        return OrderSummaryPage(source[:100], source[99].case_no if len(source) > 100 else None, 'fixture')

    def read_timeline(request):
        assert request.case_nos is not None and request.after_case_no is None
        timeline_batches.append(request.case_nos)
        return SimpleNamespace(items=tuple(t for t in timeline if t.case_no in request.case_nos), next_cursor=None)

    def read_accounting(cases):
        accounting_sizes.append(len(cases))
        return {
            case_no: None if case_no == 'CASE-100' else case_list.CaseListSource(
                case_list.CaseListAccounting(
                    48000, CollectionProgress('first' if case_no == 'CASE-101' else 'deposit', True), False,
                ),
            )
            for case_no in cases
        }

    today = date(2026, 11, 30)
    result = case_list.query_finance_case_list_page(
        read_orders, read_timeline, read_accounting, case_list.CaseListFilter('ongoing', 'first', 'all', today),
        query_text=None, after_case_no=None, page_size=20,
    )
    assert tuple(row.order.case_no for row in result.items) == ('CASE-100', 'CASE-101')
    assert result.items[0].accounting_read_failed and result.items[0].accounting is None
    assert result.total_count == 2 and result.unresolved_accounting_count == 1
    assert result.unknown_timeline_count == 0 and result.next_cursor is None
    assert accounting_sizes == [100, 1]
    assert [len(batch) for batch in timeline_batches] == [100, 1]

    filtered = case_list.query_finance_case_list_page(
        read_orders, read_timeline, read_accounting, case_list.CaseListFilter('ongoing', 'first', 'all', today),
        query_text='CASE-101', after_case_no=None, page_size=20,
    )
    assert filtered.total_count == 1 and filtered.unresolved_accounting_count == 0
    assert filtered.unresolved_accounting_case_nos == ()
    assert filtered.items == result.items[1:] and seen_order_queries[-1] == 'CASE-101'
    assert timeline_batches[-1] == ('CASE-101',)

    accounting_sizes.clear()
    following = case_list.query_finance_case_list_page(
        read_orders, read_timeline, read_accounting, case_list.CaseListFilter('all', None, 'all', today),
        query_text=None, after_case_no='CASE-020', page_size=20,
    )
    assert accounting_sizes == [20]
    assert following.unresolved_accounting_count == 0
    assert following.total_count == 101
    assert (following.items[0].order.case_no, following.next_cursor) == ('CASE-021', 'CASE-040')

    accounting_sizes.clear()
    incomplete_page = case_list.query_finance_case_list_page(
        read_orders, read_timeline, read_accounting, case_list.CaseListFilter('all', None, 'all', today),
        query_text=None, after_case_no='CASE-099', page_size=20,
    )
    assert accounting_sizes == [2]
    assert incomplete_page.total_count == 101
    assert incomplete_page.unresolved_accounting_count == 1
    assert incomplete_page.unresolved_accounting_case_nos == ('CASE-100',)
    assert incomplete_page.items[0].accounting_read_failed and incomplete_page.items[0].accounting is None
    assert incomplete_page.items[1].accounting is not None


def test_finance_case_list_anomaly_is_visible_except_for_confirmed_root_close_or_before_deposit():
    from datetime import date
    from dataclasses import replace

    from subsystems.finance_import.case_list_query import CaseListFact, CaseListFilter, _is_match

    filters = CaseListFilter('ongoing', 'first', 'future', date(2026, 12, 8))
    suspect = CaseListFact('CASE-01', True, True, True, None, None, None, accounting_read_failed=True)
    assert _is_match(suspect, filters)
    assert not _is_match(replace(suspect, historical_marked=True), filters)
    assert not _is_match(replace(suspect, deposit_eligible=False), filters)
    assert not _is_match(replace(suspect, accounting_read_failed=False), filters)


def test_finance_case_list_all_reads_formal_facts_without_timeline_or_progress():
    from datetime import date

    from subsystems.finance_import.case_list_query import (
        CaseListAccounting, CaseListFilter, CaseListSource, query_finance_case_list_page,
    )
    from subsystems.orders.stage_projection_query import OrderOperationalTimelinePage
    from subsystems.orders.summary_query import OrderSummaryItem, OrderSummaryPage

    orders = tuple(OrderSummaryItem(
        f"CASE-{number:03}", '合成客戶', '洽談中', None, None, None, None, None, None, None, None,
    ) for number in range(1, 22))
    accounting_reads = []

    def read_orders(request):
        rows = tuple(o for o in orders if request.query_text is None or request.query_text in o.case_no)
        return OrderSummaryPage(rows, None, 'fixture')

    def read_timelines(_query):
        return OrderOperationalTimelinePage((), {}, None, 'fixture')

    def read_accounting(cases):
        accounting_reads.append(tuple(cases))
        return {case: CaseListSource(
            CaseListAccounting(0 if case == 'CASE-001' else 54000, None, False), '正式月嫂',
        ) for case in cases}

    def page(query_text=None, after_case_no=None):
        return query_finance_case_list_page(
            read_orders, read_timelines, read_accounting, CaseListFilter('all', None, 'all', date(2026, 12, 2)),
            query_text=query_text, after_case_no=after_case_no, page_size=20,
        )

    first = page()
    assert first.total_count == 21 and len(first.items) == 20 and first.next_cursor == 'CASE-020'
    assert len(accounting_reads[0]) == 20 and 'CASE-021' not in accounting_reads[0]
    assert first.items[0].accounting == CaseListAccounting(0, None, False)
    assert first.items[0].order.staff_display_label == '正式月嫂'

    second = page(after_case_no=first.next_cursor)
    assert second.total_count == 21 and second.next_cursor is None
    assert accounting_reads[1] == ('CASE-021',)
    assert second.items[0].accounting == CaseListAccounting(54000, None, False)
    assert page(query_text='CASE-021').items == second.items
    assert page().items == first.items


def test_finance_case_list_exposes_pending_reasons_and_scheme_reason():
    from dataclasses import asdict
    from api.schemas.finance_import import FinanceCaseListAccountingView
    from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding, ClientCasePaymentTerms
    from subsystems.finance_import.case_list_accounting import resolve_case_collection
    from subsystems.finance_import.case_list_query import CaseListAccounting

    # 1. 歷史全額補助案缺有效補助上限（114000001 情境）
    terms_missing_limit = ClientCasePaymentTerms(
        historical_stages=True,
        pending_reasons=('historical_subsidy_limit_missing',),
        funding=ClientCaseFunding('114000001', '補助市民', None, None, 42000),
    )
    resolved_missing = resolve_case_collection(
        (), terms_missing_limit,
        has_client_cash=False, staff_total=42000, subsidy=42000, gross_total=42000,
        evidence=ReconciledSubsidyEvidence(), arrangement=None, plan=None,
    )
    assert resolved_missing.pending_reasons == ('historical_subsidy_limit_missing',)
    assert resolved_missing.collection_progress.sources_complete is False
    list_missing = CaseListAccounting(
        42000,
        resolved_missing.collection_progress,
        resolved_missing.ongoing_completed,
        accounting_pending_reasons=resolved_missing.pending_reasons,
        scheme_pending_reason=resolved_missing.scheme_reason,
        has_formal_obligations=True,
        historical_stages=True,
    )
    view_missing = FinanceCaseListAccountingView.model_validate(asdict(list_missing))
    assert view_missing.accounting_pending_reasons == ('historical_subsidy_limit_missing',)
    assert view_missing.has_formal_obligations is True
    assert view_missing.historical_stages is True

    # 2. 客戶款已收齊但待設定方案（114000002 情境）
    terms_scheme = ClientCasePaymentTerms(
        historical_stages=False,
        full_subsidy_eligibility=True,
        funding=ClientCaseFunding('114000002', '補助市民', None, None, 42000),
    )
    resolved_scheme = resolve_case_collection(
        (), terms_scheme,
        has_client_cash=False, staff_total=42000, subsidy=42000, gross_total=42000,
        evidence=ReconciledSubsidyEvidence(), arrangement=None, plan=None,
    )
    assert resolved_scheme.collection_progress.stage == 'scheme'
    assert resolved_scheme.ongoing_completed is False
    list_scheme = CaseListAccounting(
        42000,
        resolved_scheme.collection_progress,
        resolved_scheme.ongoing_completed,
        accounting_pending_reasons=resolved_scheme.pending_reasons,
        scheme_pending_reason=resolved_scheme.scheme_reason,
        has_formal_obligations=True,
        historical_stages=False,
    )
    view_scheme = FinanceCaseListAccountingView.model_validate(asdict(list_scheme))
    assert view_scheme.collection_progress.stage == 'scheme'
    assert view_scheme.ongoing_completed is False
    assert view_scheme.scheme_pending_reason == 'full_subsidy_scheme_required'


@pytest.mark.parametrize("phase", ["no_receipt", "covered", "reversed", "corrupt"])
def test_client_accounting_coverage_is_not_cash_and_reversal_restores_due(phase):
    from infrastructure.mysql.client_payments_query_repository import (
        ClientCoverageReconciliationRequired, query_case_accounting,
    )
    from infrastructure.mysql.client_subsidy_coverage_receipt_repository import (
        CoverageReceiptPayload, CoverageReceiptReversal, CoverageReceiptTarget,
        _fingerprint, _key, _snapshot,
    )

    def receipt(receipt_id, reversal=None):
        payload = CoverageReceiptPayload(
            "case", 7, (CoverageReceiptTarget("first:case", 12000),), "worker", "verified", reversal,
            government_period_receipt_id=3,
        )
        snapshot = _snapshot(payload)
        return dict(
            id=receipt_id, idempotency_key=_key("case", 7, reversal is not None), case_no="case",
            command_fingerprint=_fingerprint(snapshot), result_snapshot=snapshot, resulting_account_version=3,
        )

    original = receipt(1)
    receipts = [original] if phase != "no_receipt" else []
    if phase in {"reversed", "corrupt"}:
        receipts.append(receipt(2, CoverageReceiptReversal(1 if phase == "reversed" else 9, "rev:7")))

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass

        def execute(self, sql, _):
            if "FROM client_finance_apply_receipts" in sql:
                self.rows = [original] if "WHERE idempotency_key=%s" in sql else receipts
            elif "FROM client_obligations o" in sql:
                self.rows = [dict(
                    obligation_identity="first:case", obligation_type="first", direction="receivable_from_client",
                    due_date=None, status="settled" if phase == "covered" else "open",
                    amount_due_ntd=0 if phase == "covered" else 12000, projection_version=3,
                    after_amount_ntd=48000, account_version=3, client_name="Synthetic",
                    confirmation_kind=None, historical_event=None,
                )]
            elif "HAVING unallocated_ntd>0" not in sql and "FROM client_ledger_entries l" in sql:
                self.rows = [dict(
                    id=1, entry_type="receipt", occurred_on="2026-10-29", reversal_of_entry_id=None,
                    reversed_type=None, obligation_identity="first:case", amount_ntd=36000, format_id="sinopac",
                )]
            else:
                self.rows = []

        def fetchall(self): return self.rows
        def fetchone(self): return next(iter(self.rows), None)

    class Connection:
        def cursor(self): return Cursor()

    if phase == "corrupt":
        with pytest.raises(ClientCoverageReconciliationRequired, match="invalid_coverage_lineage"):
            query_case_accounting(Connection(), "case")
        return

    (item,), (cash,) = query_case_accounting(Connection(), "case")
    assert item.expected_ntd == 48000
    assert item.actual_ntd == cash.amount_ntd == 36000
    assert item.noncash_ntd == 0
    assert item.subsidy_covered_ntd == (12000 if phase == "covered" else 0)
    assert item.remaining_ntd == (0 if phase == "covered" else 12000)
    assert item.settled == (phase == "covered")


@pytest.mark.parametrize("coverage, expected_remaining", [(0, 12000), (12000, 0)])
def test_case_get_exposes_subsidy_coverage_separately_from_cash(coverage, expected_remaining):
    from types import SimpleNamespace
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import CaseAccounting

    case = CaseAccounting(
        "115000001", "Synthetic", 48000, 36000, None, None, 0,
        (ClientAccountingItem(
            "first:case", "receivable", "第一期", "Synthetic", 48000, 36000,
            True, "1", "2026-11-01", settled=bool(coverage), obligation_type="first",
            subsidy_covered_ntd=coverage,
        ),),
        (), (), (),
        subsidy_ntd=12000,
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_accounting_workspace] = lambda: SimpleNamespace(query=lambda _: case)
    with TestClient(app) as client:
        response = client.get("/cases/115000001/accounting")

    assert response.status_code == 200
    item = response.json()["data"]["client_items"][0]
    assert item["subsidy_covered_ntd"] == coverage
    assert item["noncash_ntd"] == 0
    assert item["expected_ntd"] == 48000
    assert item["actual_ntd"] == 36000
    assert item["remaining_ntd"] == expected_remaining
    assert item["settled"] is bool(coverage)


@pytest.mark.parametrize("coverage, complete", [(0, False), (11000, False), (12000, True)])
def test_current_split_coverage_completes_collection_without_inventing_cash(coverage, complete):
    from domains.finance_import.statement_archive import CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace

    class State:
        def case_client(self, _): return "Synthetic"
        def dismissed(self, _, **kwargs): return {}

    case_no = "115000001"
    items = tuple(
        ClientAccountingItem(
            stage, "receivable", stage, "Synthetic", expected, received, received > 0,
            "1", "2026-11-01", settled=received + covered >= expected,
            payment_stage=stage, subsidy_covered_ntd=covered,
        )
        for stage, expected, received, covered in (
            ("deposit", 0, 0, 0), ("first", 48000, 36000, coverage), ("second", 0, 0, 0),
        )
    )
    workspace = AccountingWorkspace(
        State(), lambda *args, **kwargs: (items, ()), lambda *args, **kwargs: ((), ()),
        plan=lambda case: CaseSubsidyPlan(case, 1, (SubsidyPlanEvent(1, "split", "admin:1", "2026-11-01"),)),
        case_total=lambda _: 48000, subsidy=lambda _: 12000,
        subsidy_evidence=lambda *args, **kwargs: ReconciledSubsidyEvidence((("client:20", 36000),)),
    )
    result = workspace.query(case_no)
    assert result.scheme == "split"
    assert result.receivable_ntd == 48000
    assert result.received_ntd == result.customer_paid_ntd == 36000
    assert result.customer_fully_received is True
    assert result.remaining_in_ntd == 0
    assert result.collection_progress is not None and result.collection_progress.stage == "scheme"
    assert result.ongoing_completed is complete


def test_finance_case_list_ongoing_skips_historical_accounting_completed_and_preserves_unknown(monkeypatch):
    from datetime import date
    from types import SimpleNamespace

    from domains.finance_import.statement_archive import CollectionProgress
    from domains.orders.lifecycle import OrderLifecycleStatus
    from subsystems.finance_import import case_list_query as case_list
    from subsystems.orders.summary_query import OrderSummaryItem, OrderSummaryPage

    orders = (
        OrderSummaryItem("CASE-HIST-DONE", "已結清客戶", OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED.value, None, None, None, None, None, None, None, None),
        OrderSummaryItem("CASE-ONGOING", "進行中客戶", OrderLifecycleStatus.ESTABLISHED.value, None, None, None, None, None, None, None, None),
    )
    monkeypatch.setattr(case_list, "_deposit_entered", lambda _source: True)
    seen_timelines: list[tuple[str, ...]] = []
    seen_accounting: list[tuple[str, ...]] = []

    def read_orders(_request):
        return OrderSummaryPage(orders, None, "fixture")

    def read_timelines(request):
        seen_timelines.append(request.case_nos or ())
        return SimpleNamespace(
            items=tuple(SimpleNamespace(case_no=c) for c in (request.case_nos or ())),
            next_cursor=None,
        )

    def read_accounting(cases):
        seen_accounting.append(tuple(cases))
        return {
            case_no: case_list.CaseListSource(
                case_list.CaseListAccounting(36000, CollectionProgress("first", True), False),
            )
            for case_no in cases
        }

    result = case_list.query_finance_case_list_page(
        read_orders, read_timelines, read_accounting,
        case_list.CaseListFilter("ongoing", None, "all", date(2026, 12, 3)),
        query_text=None, after_case_no=None, page_size=20,
    )
    assert tuple(row.order.case_no for row in result.items) == ("CASE-ONGOING",)
    assert seen_timelines == [("CASE-ONGOING",)]
    assert seen_accounting == [("CASE-ONGOING",)]
    assert result.unknown_timeline_count == 0
    assert result.unresolved_accounting_count == 0


def test_unset_subsidy_scheme_does_not_infer_from_receipts_and_frozen_plan_returns_reminder():
    from domains.finance_import.statement_archive import (
        CaseArrangement,
        CaseSubsidyPlan,
        ReconciledSubsidyEvidence,
    )
    from shared_kernel.accounting_freeze import ACCOUNTING_FREEZE_REMINDER
    from shared_kernel.fingerprints import fingerprint_payload
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace, SubsidyPlanPreview
    from subsystems.finance_import.case_list_accounting import resolve_case_collection

    client_items = (
        ClientAccountingItem("dep", "receivable", "訂金", "測試客戶", 12000, 12000, True, "1", "2026-09-25", True, payment_stage="deposit"),
        ClientAccountingItem("first", "receivable", "一期", "測試客戶", 14400, 0, False, "1", "2026-10-01", False, payment_stage="first"),
    )
    resolved = resolve_case_collection(
        client_items,
        ClientCasePaymentTerms(),
        has_client_cash=True,
        staff_total=26400,
        subsidy=12000,
        gross_total=14400,
        evidence=ReconciledSubsidyEvidence(receipts=(("client:1", 12000),)),
        arrangement=CaseArrangement("115000337"),
        plan=CaseSubsidyPlan("115000337"),
    )
    assert resolved.scheme == "unknown"
    assert resolved.scheme_reason is None

    saved_plans = []
    applied_previews = []

    class FakeState:
        def begin(self): pass
        def commit(self): pass
        def rollback(self): pass
        def case_client(self, _): return "測試客戶"
        def lock_arrangement_case(self, _): pass
        def arrangement(self, case_no, **_kwargs): return CaseArrangement(case_no)
        def subsidy_plan(self, case_no, **_kwargs):
            return CaseSubsidyPlan(case_no, len(saved_plans), tuple(saved_plans))
        def subsidy_plan_command(self, _key): return None
        def append_subsidy_plan(self, _case_no, version, scheme, actor, _key, *, preview=None):
            from domains.finance_import.statement_archive import SubsidyPlanEvent
            saved_plans.append(SubsidyPlanEvent(version, scheme, actor, "2026-10-07T00:00:00Z"))

    fp = fingerprint_payload({"case": "115000337", "scheme": "split", "frozen": True})
    frozen_preview = SubsidyPlanPreview(
        "115000337", "split", 0, 12000, 26400, True, (), None, fp,
        manual_adjustment_reminder=ACCOUNTING_FREEZE_REMINDER,
    )
    workspace = AccountingWorkspace(
        FakeState(),
        lambda *args, **kwargs: ((), ()),
        lambda *args, **kwargs: ((), ()),
        subsidy_plan_preview=lambda *_args, **_kwargs: frozen_preview,
        subsidy_plan_apply=lambda preview, actor, key: applied_previews.append((preview, actor, key)),
    )
    preview = workspace.preview_subsidy_plan("115000337", "split", 0)
    assert preview.confirmation_only is True
    assert preview.payables == ()
    assert preview.manual_adjustment_reminder == ACCOUNTING_FREEZE_REMINDER

    result = workspace.save_subsidy_plan("115000337", "split", 0, "manual:frozen-split", "tester", fp.value)
    assert result.plan.selected_scheme == "split"
    assert result.manual_adjustment_reminder == ACCOUNTING_FREEZE_REMINDER
    assert applied_previews == [(frozen_preview, "tester", "manual:frozen-split")]


def test_finance_case_list_ongoing_prefilter_preserves_reopened_unknown_and_cursor(monkeypatch):
    from datetime import date
    from types import SimpleNamespace

    from api.dependencies.admin_auth import require_system_admin
    from api.dependencies.finance_import import get_finance_case_list_query
    from domains.finance_import.statement_archive import CollectionProgress
    from domains.orders.lifecycle import OrderLifecycleStatus
    from subsystems.finance_import import case_list_query as case_list
    from subsystems.orders.summary_query import OrderSummaryItem, OrderSummaryPage

    done = {"CASE-002", "CASE-005", "CASE-011", "CASE-017", "CASE-023", "CASE-029"}
    reopened = {"CASE-007", "CASE-019"}

    def order(number):
        case_no = f"CASE-{number:03}"
        if case_no in done:
            status = OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED.value
        elif case_no in reopened:
            status = OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED.value
        else:
            status = OrderLifecycleStatus.ESTABLISHED.value
        return OrderSummaryItem(case_no, "合成客戶", status, None, None, None, None, None, None, None, None)

    orders = tuple(order(number) for number in range(1, 34))
    monkeypatch.setattr(case_list, "_deposit_entered", lambda _source: True)
    seen_timelines: list[tuple[str, ...]] = []
    seen_accounting: list[tuple[str, ...]] = []

    def read_orders(_request):
        return OrderSummaryPage(orders, None, "fixture")

    def read_timelines(request):
        case_nos = request.case_nos or ()
        seen_timelines.append(case_nos)
        return SimpleNamespace(
            items=tuple(SimpleNamespace(case_no=c) for c in case_nos if c != "CASE-013"),
            next_cursor=None,
        )

    def read_accounting(cases):
        seen_accounting.append(tuple(cases))
        return {
            case_no: None if case_no == "CASE-031" else case_list.CaseListSource(
                case_list.CaseListAccounting(
                    36000, CollectionProgress("first", True), case_no == "CASE-027",
                ),
            )
            for case_no in cases
        }

    expected = tuple(
        o.case_no for o in orders
        if o.case_no not in done and o.case_no not in {"CASE-013", "CASE-027"}
    )
    assert len(expected) == 25

    first = case_list.query_finance_case_list_page(
        read_orders, read_timelines, read_accounting,
        case_list.CaseListFilter("ongoing", None, "all", date(2026, 12, 3)),
        query_text=None, after_case_no=None, page_size=20,
    )
    assert tuple(row.order.case_no for row in first.items) == expected[:20]
    assert first.total_count == 25
    assert first.next_cursor == expected[19]
    assert first.unknown_timeline_count == 1
    assert first.unresolved_accounting_count == 1
    assert 'CASE-031' not in {row.order.case_no for row in first.items}
    assert first.unresolved_accounting_case_nos == ('CASE-031',)
    assert seen_timelines == [tuple(o.case_no for o in orders if o.case_no not in done)]
    assert len(seen_timelines[0]) == 27
    assert seen_accounting == [tuple(c for c in seen_timelines[0] if c != "CASE-013")]
    assert len(seen_accounting[0]) == 26
    assert reopened <= set(seen_accounting[0])

    second = case_list.query_finance_case_list_page(
        read_orders, read_timelines, read_accounting,
        case_list.CaseListFilter("ongoing", None, "all", date(2026, 12, 3)),
        query_text=None, after_case_no=first.next_cursor, page_size=20,
    )
    assert tuple(row.order.case_no for row in second.items) == expected[20:]
    assert second.total_count == 25
    assert second.next_cursor is None

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: object()
    app.dependency_overrides[get_finance_case_list_query] = lambda: (
        lambda filters, **kwargs: case_list.query_finance_case_list_page(
            read_orders, read_timelines, read_accounting, filters, **kwargs,
        )
    )
    with TestClient(app) as client:
        response = client.get('/accounting/case-list?page_size=20')
    assert response.status_code == 200
    data = response.json()['data']
    assert data['unresolved_accounting_count'] == 1
    assert data['unresolved_accounting_case_nos'] == ['CASE-031']
    assert data['next_cursor'] == expected[19]

    bounded = case_list.query_finance_case_list_page(
        read_orders, read_timelines, lambda cases: dict.fromkeys(cases),
        case_list.CaseListFilter("ongoing", None, "all", date(2026, 12, 3)),
        query_text=None, after_case_no=None, page_size=1,
    )
    failed_numbers = tuple(o.case_no for o in orders if o.case_no not in done | {"CASE-013"})
    assert bounded.unresolved_accounting_count == len(failed_numbers) == 26
    assert bounded.unresolved_accounting_case_nos == failed_numbers[:20]


@pytest.mark.parametrize(
    ("staff_name", "staff_parties", "scheduled_label", "recommended_label", "expected"),
    [
        (None, None, None, "U01 甲、U02 乙", "U01 甲、U02 乙"),
        ("甲、乙", "甲", "U01 甲、U02 乙", None, "U01 甲、U02 乙"),
        ("甲、乙", "U01 甲", "U01 甲、U02 乙", None, "U01 甲、U02 乙"),
        ("同名", "U01 同名", "U01 同名、U02 同名", None, "U01 同名、U02 同名"),
        ("乙、甲", "甲、丙", None, None, "甲、丙、乙"),
        (None, None, "U01 甲、U02 乙", "U03 丙", "U01 甲、U02 乙"),
    ],
)
def test_finance_case_list_keeps_related_caregivers_before_and_after_payroll(
    staff_name, staff_parties, scheduled_label, recommended_label, expected,
):
    from datetime import date

    from subsystems.finance_import.case_list_query import (
        CaseListAccounting, CaseListFilter, CaseListSource, query_finance_case_list_page,
    )
    from subsystems.orders.stage_projection_query import OrderOperationalTimelinePage
    from subsystems.orders.summary_query import OrderSummaryItem, OrderSummaryPage

    order = OrderSummaryItem(
        "CASE-001", "合成客戶", "訂單成立", staff_name, None, None, None, None, None, None, None,
        scheduled_staff_display_label=scheduled_label, recommended_staff_display_label=recommended_label,
    )
    page = query_finance_case_list_page(
        lambda _request: OrderSummaryPage((order,), None, "fixture"),
        lambda _query: OrderOperationalTimelinePage((), {}, None, ""),
        lambda _cases: {"CASE-001": CaseListSource(CaseListAccounting(54000, None, False), staff_parties)},
        CaseListFilter("all", None, "all", date(2026, 12, 2)),
        query_text=None, after_case_no=None, page_size=20,
    )
    assert page.items[0].order.staff_display_label == expected


@pytest.mark.parametrize(
    "scheme, received, covered, customer_due, month_expected, remaining",
    [
        ("split", 24000, 0, 24000, 24000, 0),
        ("split", 24000, 4000, 24000, 24000, 0),
        ("split", 24000, 12000, 24000, 24000, 0),
        ("split", 20000, 4000, 24000, 24000, 4000),
        ("direct", 24000, 0, 24000, 24000, 0),
        ("advance", 24000, 0, 24000, 36000, 12000),
    ],
)
def test_confirmed_scheme_projects_customer_collection_across_list_drawer_and_monthly(
    scheme, received, covered, customer_due, month_expected, remaining,
):
    from types import SimpleNamespace

    from domains.finance_import.statement_archive import CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    from subsystems.finance_import.case_list_accounting import resolve_case_collection
    from subsystems.finance_import.monthly_accounting import MonthlyAccountingQuery

    case_no = "SPLIT-COLLECTION"
    items = tuple(
        ClientAccountingItem(
            stage, "receivable", stage, "Customer", expected, paid, bool(paid),
            "1", "2026-10-01", payment_stage=stage, subsidy_covered_ntd=formal,
        ) for stage, expected, paid, formal in (
            ("deposit", 8000, 8000, 0),
            ("first", 22000, received - 8000, 0),
            ("second", 6000, 0, min(covered, 6000)),
        )
    )
    if covered > 6000:
        from dataclasses import replace
        items = (items[0], replace(items[1], subsidy_covered_ntd=covered - 6000), items[2])
    plan = CaseSubsidyPlan(case_no, 1, (SubsidyPlanEvent(1, scheme, "fixture", "2026-10-02"),))
    evidence = ReconciledSubsidyEvidence((("client:1", received),))
    terms = ClientCasePaymentTerms()
    collection = resolve_case_collection(
        items, terms, has_client_cash=True, staff_total=36000, subsidy=12000,
        gross_total=36000, evidence=evidence, arrangement=None, plan=plan,
    )
    assert collection.collection_progress.remaining_ntd == (6000 if scheme == "advance" else remaining)
    assert collection.collection_progress.stage == ("first" if remaining else "scheme")
    if scheme == "split":
        assert collection.ongoing_completed is (covered == 12000)
    if scheme == "direct":
        assert collection.ongoing_completed
    state = SimpleNamespace(case_client=lambda _: "Customer", dismissed=lambda *args, **kwargs: {})
    workspace = AccountingWorkspace(
        state, lambda *args, **kwargs: (items, ()), lambda *args, **kwargs: ((), ()),
        plan=lambda _: plan, subsidy=lambda _: 12000, case_total=lambda _: 36000,
        payment_terms=lambda _: terms, subsidy_evidence=lambda *args, **kwargs: evidence,
    )
    case = workspace.query(case_no)
    assert case.customer_amount_ntd == 36000
    assert case.client_items == items and case.received_ntd == received
    assert case.client_net_payable_ntd == customer_due and case.remaining_in_ntd == remaining
    source = SimpleNamespace(
        case_categories=lambda: {case_no: "subsidy"}, historical_markers=lambda: (),
        reporting_cases=lambda *args: (case_no,),
        prior_receivable_cases=lambda _: (case_no,),
        bank_facts=lambda *_: (), recognitions=lambda *_: (),
    )
    from datetime import date

    query = MonthlyAccountingQuery(source, workspace.query)
    monthly = query.receivables("2026-10", "all")
    assert sum(row.expected_ntd for row in monthly.items) == month_expected
    assert sum(row.remaining_ntd for row in monthly.items) == remaining
    assert sum(row.actual_ntd for row in monthly.items) == received

    prior = query.query("2026-11", "2026-11", "all", today=date(2026, 11, 1))
    assert prior.prior_overdue_receivable_ntd == remaining
    if remaining == 0:
        assert prior.prior_overdue_receivable_count == 0
        assert prior.earliest_prior_overdue_month is None

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_accounting_workspace] = lambda: workspace
    with TestClient(app) as client:
        response = client.get(f"/cases/{case_no}/accounting")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["case_total_ntd"] == 36000 and data["subsidy_ntd"] == 12000
    assert data["client_net_payable_ntd"] == customer_due
    assert data["client_items"][1]["remaining_ntd"] == items[1].remaining_ntd
    assert data["client_items"][1]["collection_remaining_ntd"] == (None if scheme == "advance" else remaining)


def test_projection_respects_existing_net_billing_and_switches_on_committed_scheme_only():
    from domains.client_finance.obligation_balance_projection import CustomerCollectionStage, project_customer_subsidy_collection
    from domains.finance_import.statement_archive import CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    from types import SimpleNamespace

    net = (CustomerCollectionStage("first", "first", 24000, 4000, 0),)
    projected, = project_customer_subsidy_collection(net, case_total_ntd=36000, subsidy_ntd=12000)
    assert (projected.expected_ntd, projected.remaining_ntd) == (24000, 4000)
    items = tuple(
        ClientAccountingItem(stage, "receivable", stage, "Customer", expected, actual, bool(actual),
                             "1", "2026-10-01", payment_stage=stage)
        for stage, expected, actual in (("deposit", 0, 0), ("first", 36000, 24000), ("second", 0, 0))
    )
    case_no = "SWITCH"
    events = []
    evidence = ReconciledSubsidyEvidence((("receipt:1", 24000),))
    state = SimpleNamespace(case_client=lambda _: "Customer", dismissed=lambda *args, **kwargs: {})
    workspace = AccountingWorkspace(
        state, lambda *args, **kwargs: (items, ()), lambda *args, **kwargs: ((), ()),
        plan=lambda _: CaseSubsidyPlan(case_no, len(events), tuple(events)),
        subsidy=lambda _: 12000, case_total=lambda _: 36000,
        payment_terms=lambda _: ClientCasePaymentTerms(),
        subsidy_evidence=lambda *args, **kwargs: evidence,
    )
    assert workspace.query(case_no).remaining_in_ntd == 12000
    for version, scheme, expected in ((1, "split", 0), (2, "advance", 12000), (3, "direct", 0)):
        events.append(SubsidyPlanEvent(version, scheme, "fixture", "2026-10-02"))
        result = workspace.query(case_no)
        assert result.remaining_in_ntd == expected and result.client_items == items
    evidence = ReconciledSubsidyEvidence((("receipt:1", 24000),), staff_payouts=("payout:1",))
    blocked = workspace.query(case_no)
    assert blocked.scheme_conflict and blocked.remaining_in_ntd == 12000


@pytest.mark.parametrize(
    "nominals, paid, formal, conflict, remaining_by_stage, active_stage",
    [
        ((6000, 24000, 6000), (0, 0, 0), 0, False, (6000, 3600, 0), "deposit"),
        ((6000, 24000, 6000), (6000, 3600, 0), 0, False, (0, 0, 0), "scheme"),
        ((6000, 24000, 6000), (6000, 1200, 0), 4000, False, (0, 2400, 0), "first"),
        ((0, 13200, 6000), (0, 9600, 0), 0, False, (0, 0, 0), "scheme"),
        ((0, 9600, 0), (0, 4000, 0), 0, False, (0, 5600, 0), "first"),
        ((6000, 24000, 6000), (6000, 3600, 0), 0, True, (0, 20400, 6000), "first"),
    ],
    ids=("stale-unpaid", "stale-paid", "stale-formal-credit", "current-gross", "current-net", "conflicting-evidence"),
)
def test_direct_collection_uses_current_principal_without_rewriting_original_rows(
    monkeypatch, nominals, paid, formal, conflict, remaining_by_stage, active_stage,
):
    from types import SimpleNamespace

    from domains.finance_import.statement_archive import CaseSubsidyPlan, ReconciledSubsidyEvidence, SubsidyPlanEvent
    from infrastructure.mysql import client_reminder_collection
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
    from subsystems.finance_import.accounting_workspace import AccountingWorkspace
    from subsystems.finance_import.case_list_accounting import resolve_case_collection

    case_no = "SHORTENED-DIRECT"
    stages = ("deposit", "first", "second")
    items = tuple(
        ClientAccountingItem(
            stage, "receivable", stage, "Customer", nominal, received, bool(received),
            "1", "2026-10-01", payment_stage=stage, subsidy_covered_ntd=formal if stage == "second" else 0,
        )
        for stage, nominal, received in zip(stages, nominals, paid, strict=True)
    )
    plan = CaseSubsidyPlan(case_no, 1, (SubsidyPlanEvent(1, "direct", "fixture", "2026-10-02"),))
    evidence = ReconciledSubsidyEvidence(
        tuple((stage, amount) for stage, amount in zip(stages, paid, strict=True) if amount),
        staff_payouts=("conflicting-subsidy-payout",) if conflict else (),
    )
    terms = ClientCasePaymentTerms()
    collection = resolve_case_collection(
        items, terms, has_client_cash=bool(sum(paid)), staff_total=19200, subsidy=9600,
        gross_total=19200, evidence=evidence, arrangement=None, plan=plan,
    )
    state = SimpleNamespace(case_client=lambda _: "Customer", dismissed=lambda *args, **kwargs: {})
    workspace = AccountingWorkspace(
        state, lambda *args, **kwargs: (items, ()), lambda *args, **kwargs: ((), ()),
        plan=lambda _: plan, subsidy=lambda _: 9600, case_total=lambda _: 19200,
        payment_terms=lambda _: terms, subsidy_evidence=lambda *args, **kwargs: evidence,
    )
    case = workspace.query(case_no)
    assert case.client_net_payable_ntd == 9600
    assert case.customer_amount_ntd == sum(nominals)
    assert case.received_ntd == sum(paid)
    assert case.client_items == items
    assert sum(item.subsidy_covered_ntd for item in case.client_items) == formal
    assert case.remaining_in_ntd == sum(remaining_by_stage)
    assert collection.collection_progress.stage == active_stage
    expected_active_amount = remaining_by_stage[stages.index(active_stage)] if active_stage in stages else 0
    assert collection.collection_progress.remaining_ntd == expected_active_amount
    assert collection.conflict is conflict

    source = SimpleNamespace(customer_collection=collection.customer_collection, accounting_read_failed=False)
    monkeypatch.setattr(client_reminder_collection, "_collection_sources", lambda _connection, _cases: {case_no: source})
    effective_rows = client_reminder_collection.effective_reminder_rows(
        object(),
        [
            dict(case_no=case_no, case_status="in_service", subsidy_candidate=True,
                 obligation_identity=item.identity, amount_due_ntd=item.remaining_ntd)
            for item in items
        ],
    )
    assert tuple(row["amount_due_ntd"] for row in effective_rows) == remaining_by_stage


def test_finance_case_list_status_filter_is_applied_before_pagination_and_failures(monkeypatch):
    from datetime import date
    from types import SimpleNamespace

    from api.dependencies.admin_auth import require_system_admin
    from api.dependencies.finance_import import get_finance_case_list_query
    from domains.finance_import.statement_archive import CollectionProgress
    from domains.orders.lifecycle import OrderLifecycleStatus as Status
    from subsystems.finance_import import case_list_query as case_list
    from subsystems.orders.stage_projection_query import OrderOperationalTimelinePage
    from subsystems.orders.summary_query import OrderSummaryItem, OrderSummaryPage

    statuses = (
        Status.CANCELLED, Status.ESTABLISHED_UNSERVED, Status.IN_SERVICE, Status.ESTABLISHED,
        Status.HISTORICAL_IN_SERVICE, Status.HISTORICAL_UNSERVED, Status.HISTORICAL_SERVICE_COMPLETED,
    )
    orders = tuple(
        OrderSummaryItem(
            f"CASE-{number:03}", "合成客戶", status.value, None, None, None, None, None, None, None, None,
        )
        for number, status in enumerate(statuses, 1)
    )
    bad_in_service, bad_outside_filter = "CASE-005", "CASE-001"
    examined = []
    monkeypatch.setattr(case_list, "_deposit_entered", lambda _item: True)

    def read_orders(request):
        if request.after_case_no is None:
            return OrderSummaryPage(orders[:4], "CASE-004", "fixture")
        assert request.after_case_no == "CASE-004"
        return OrderSummaryPage(orders[4:], None, "fixture")

    def read_timelines(request):
        return OrderOperationalTimelinePage(
            tuple(SimpleNamespace(case_no=case_no) for case_no in request.case_nos), {}, None, "",
        )

    def read_accounting(cases):
        examined.extend(cases)
        return {
            case_no: case_list.CaseListSource(
                case_list.CaseListAccounting(
                    36000, CollectionProgress("first", True), False,
                    accounting_pending_reasons=("case_list_client_balance_unavailable",) if failed else (),
                ),
                accounting_read_failed=failed,
            )
            for case_no in cases
            for failed in (case_no in {bad_in_service, bad_outside_filter},)
        }

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: object()
    app.dependency_overrides[get_finance_case_list_query] = (
        lambda: lambda filters, **kwargs: case_list.query_finance_case_list_page(
            read_orders, read_timelines, read_accounting, filters, **kwargs,
        )
    )

    with TestClient(app) as client:
        base = "/accounting/case-list?page_size=1&order_status=in_service"
        first = client.get(base)
        assert first.status_code == 200
        page = first.json()["data"]
        assert page["total_count"] == 2
        assert page["next_cursor"] == "CASE-003"
        assert page["unresolved_accounting_case_nos"] == [bad_in_service]
        assert page["items"][0]["order"]["case_no"] == "CASE-003"
        assert examined == ["CASE-003", "CASE-005"]

        second = client.get(f"{base}&after_case_no={page['next_cursor']}").json()["data"]
        assert second["total_count"] == 2
        assert second["next_cursor"] is None
        assert second["items"][0]["order"]["case_no"] == bad_in_service
        assert second["items"][0]["accounting_read_failed"]
        assert second["items"][0]["accounting"]["accounting_pending_reasons"] == [
            "case_list_client_balance_unavailable",
        ]

        for status, numbers in {
            "terminated_without_service": ["CASE-002", "CASE-006"],
            "cancelled": ["CASE-001"],
            "not_started": ["CASE-004"],
            "completed": ["CASE-007"],
        }.items():
            response = client.get(f"/accounting/case-list?sub_tab=all&order_status={status}")
            assert response.status_code == 200
            page = response.json()["data"]
            assert page["total_count"] == len(numbers)
            assert [entry["order"]["case_no"] for entry in page["items"]] == numbers
        assert client.get("/accounting/case-list?order_status=bogus").status_code == 422


def test_monthly_prior_overdue_excludes_paid_root_category_and_today():
    from dataclasses import replace
    from datetime import date
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem

    query, _ = _monthly_query()
    original_query = query.case_query

    def case_query(case_no):
        original = original_query(case_no)
        due = ClientAccountingItem("older", "receivable", "訂金", "客戶", 5000, 1400, True, "1", "2026-08-15")
        current = replace(due, identity="current", due_date="2026-10-15", expected_ntd=2500, actual_ntd=0)
        today = replace(due, identity="today", due_date="2026-09-30")
        return replace(original, client_items=(due, current, today)) if case_no != "S2" else original

    query.case_query = case_query
    results = query.query("2026-10", "2026-10", "subsidy", today=date(2026, 9, 30))
    assert results.prior_overdue_receivable_count == 1
    assert results.prior_overdue_receivable_ntd == 3600
    assert results.earliest_prior_overdue_month == "2026-08"
    assert results.rows[0].expected_in_ntd == results.rows[0].remaining_in_ntd == 2500
    assert [item.identity for item in results.rows[0].items] == ["current"]
    expanded = query.query("2026-08", "2026-10", "subsidy", today=date(2026, 9, 30))
    assert expanded.prior_overdue_receivable_count == 0
    assert expanded.rows[0].remaining_in_ntd == 3600


@pytest.mark.parametrize(("entry_kind", "obligation_kind", "expected"), [
    ("refund_reversal", "refund", "客戶退匯"),
    ("subsidy_advance_reversal", "subsidy_return", "客戶退匯"),
    ("refund", "refund", "客戶退款"),
    ("subsidy_advance", "subsidy_return", "退客戶先墊補助"),
])
def test_archive_purpose_renders_reversal_instead_of_original_payout(entry_kind, obligation_kind, expected):
    from unittest.mock import Mock

    from infrastructure.mysql.finance_statement_archive_repository import _load_row_purposes

    cursor = Mock()
    cursor.fetchall.return_value = [{
        "row_id": 123, "proof_source": "client_ledger", "entry_type": entry_kind,
        "obligation_type": obligation_kind, "item_identity": "refund:case-1", "ordinal": 1,
    }]

    assert _load_row_purposes(cursor, (123,), {123: {"bank": "sinopac"}}) == {123: expected}


@pytest.mark.parametrize("refund_state", ["open", "partially_paid", "closed", "no_refund"])
def test_direct_scheme_never_leaves_a_pending_subsidy_refund(monkeypatch, refund_state):
    from contextlib import nullcontext
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import Mock
    from infrastructure.mysql import accounting_workspace_repository, payroll_installments, subsidy_confirmation_repository
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import ArrangementNotReady

    state, workspace = _plan_workspace()
    workspace.save_subsidy_plan('PLAN-CASE', 'advance', 0, 'advance', 'admin:1')
    item = ClientAccountingItem('refund', 'payable', '補助退款', '客戶', 12000,
                                3000 if refund_state == 'partially_paid' else 0,
                                refund_state == 'partially_paid', 'v1', '2026-12-01',
                                settled=refund_state == 'closed', obligation_type='subsidy_return')
    detail = SimpleNamespace(client_items=() if refund_state == 'no_refund' else (item,), staff_items=(),
                             subsidy_plan=state.subsidy_plan('PLAN-CASE'), subsidy_ntd=9600,
                             staff_receivable_ntd=19200)
    workspace.query = lambda *a, **kw: detail
    connection = SimpleNamespace(cursor=lambda: nullcontext(Mock()))
    monkeypatch.setattr(accounting_workspace_repository, 'build_accounting_workspace', lambda _: workspace)
    monkeypatch.setattr(accounting_workspace_repository, 'query_subsidy_payable_handoff',
                        lambda *a, **kw: SimpleNamespace(service_completed=True))
    monkeypatch.setattr(payroll_installments, 'query_subsidy_completion_date', lambda *a, **kw: None)
    monkeypatch.setattr(subsidy_confirmation_repository, '_subsidy_plan_freeze_state', lambda *a, **kw: True)
    workspace.subsidy_plan_preview = partial(subsidy_confirmation_repository.preview_manual_subsidy_plan, connection)

    preview = workspace.preview_subsidy_plan('PLAN-CASE', 'direct', 1)
    if refund_state in {'open', 'partially_paid'}:
        assert preview.blocker == 'direct_arrangement_pending_subsidy_return'
        with pytest.raises(ArrangementNotReady, match=preview.blocker):
            workspace.save_subsidy_plan('PLAN-CASE', 'direct', 1, 'direct', 'admin:1', preview.fingerprint.value)
        assert len(state.events) == 1 and state.rollbacks == 1
    else:
        assert preview.blocker is None
        workspace.save_subsidy_plan('PLAN-CASE', 'direct', 1, 'direct', 'admin:1', preview.fingerprint.value)
        assert len(state.events) == 2 and state.rollbacks == 0


@pytest.mark.parametrize("latest_ntd", [9600, 18000, 0])
def test_current_advance_refund_reconfirmation_reuses_one_unpaid_owner_item(monkeypatch, latest_ntd):
    from contextlib import nullcontext
    from datetime import date
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import Mock
    from infrastructure.mysql import (
        accounting_workspace_repository, client_difference_repository, payroll_installments,
        subsidy_confirmation_repository,
    )
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.finance_import.accounting_workspace import AccountingConflict

    state, workspace = _plan_workspace()
    workspace.save_subsidy_plan('PLAN-CASE', 'advance', 0, 'advance', 'admin:1')
    refund = ClientAccountingItem('refund', 'payable', '補助退款', '客戶', 12000, 0, False, 'v1', '2026-12-01',
                                  obligation_type='subsidy_return')
    detail = SimpleNamespace(client_items=(refund,), staff_items=(), subsidy_plan=state.subsidy_plan('PLAN-CASE'),
                             subsidy_ntd=latest_ntd, staff_receivable_ntd=19200, historical_stages=False,
                             scheme='unknown' if latest_ntd == 0 else 'advance', scheme_conflict=latest_ntd == 0,
                             scheme_pending_reason='zero_subsidy_funding_conflict' if latest_ntd == 0 else None,
                             subsidy_pending_reason=None, scheme_case_total_ntd=19200, funding=None)
    workspace.query = lambda *a, **kw: detail
    cursor = Mock()
    cursor.fetchall.return_value = ({'obligation_identity': 'refund', 'status': 'open', 'amount_due_ntd': 12000,
                                     'nominal': 12000, 'due_date': date(2026, 12, 1), 'current_event_id': 7,
                                     'has_history': False, 'amount_mode': None},)
    connection = SimpleNamespace(cursor=lambda: nullcontext(cursor))
    production_preview = accounting_workspace_repository.build_accounting_workspace(connection).subsidy_plan_preview
    monkeypatch.setattr(accounting_workspace_repository, 'build_accounting_workspace', lambda _: workspace)
    monkeypatch.setattr(accounting_workspace_repository, 'query_subsidy_payable_handoff',
                        lambda *a, **kw: SimpleNamespace(service_completed=True, client_subsidy_reason=None))
    monkeypatch.setattr(payroll_installments, 'query_subsidy_completion_date', lambda *a, **kw: date(2026, 11, 29))
    monkeypatch.setattr(subsidy_confirmation_repository, '_subsidy_plan_freeze_state', lambda *a, **kw: True)
    update = Mock()
    monkeypatch.setattr(client_difference_repository, 'correct_unpaid_subsidy_return', update)
    workspace.subsidy_plan_preview = production_preview
    workspace.subsidy_plan_apply = partial(subsidy_confirmation_repository.apply_manual_subsidy_plan, connection)

    preview = workspace.preview_subsidy_plan('PLAN-CASE', 'advance', 1)
    assert len(preview.payables) == 1
    assert preview.original_unpaid_refund_ntd == 12000
    payable, = preview.payables
    assert (payable.identity, payable.amount_ntd, payable.due_date) == ('refund', latest_ntd, '2026-12-01')
    assert not update.called
    detail.subsidy_pending_reason = 'rate_snapshot_missing'
    assert not workspace.preview_subsidy_plan('PLAN-CASE', 'advance', 1).payables
    detail.subsidy_pending_reason = None
    detail.scheme_conflict = True
    original_scheme_reason = detail.scheme_pending_reason
    detail.scheme_pending_reason = 'subsidy_confirmation_evidence_changed'
    assert not workspace.preview_subsidy_plan('PLAN-CASE', 'advance', 1).payables
    detail.scheme_conflict = latest_ntd == 0
    detail.scheme_pending_reason = original_scheme_reason
    # Receipt posted after the preview invalidates it, even if the whole case stays frozen.
    rows = cursor.fetchall.return_value
    cursor.fetchall.return_value = ({**rows[0], "has_history": True},)
    from subsystems.finance_import.accounting_workspace import ArrangementNotReady
    expected_error = ArrangementNotReady if latest_ntd == 0 else AccountingConflict
    expected_code = 'zero_subsidy_funding_conflict' if latest_ntd == 0 else 'subsidy_plan_preview_changed'
    with pytest.raises(expected_error, match=expected_code):
        workspace.save_subsidy_plan('PLAN-CASE', 'advance', 1, 'stale', 'admin:1', preview.fingerprint.value)
    assert not update.called
    assert len(state.events) == 1
    cursor.fetchall.return_value = rows

    workspace.save_subsidy_plan('PLAN-CASE', 'advance', 1, 'update', 'admin:1', preview.fingerprint.value)
    workspace.save_subsidy_plan('PLAN-CASE', 'advance', 1, 'update', 'admin:1', preview.fingerprint.value)
    update.assert_called_once_with(cursor, 'PLAN-CASE', 'refund', latest_ntd, 7, 'update', 'admin:1')
    assert len(state.events) == 2
    automatic = subsidy_confirmation_repository.preview_manual_subsidy_plan(connection, 'PLAN-CASE', 'advance', 1)
    assert automatic.payables == ()
    if latest_ntd == 0:
        assert automatic.blocker == 'zero_subsidy_funding_conflict'
    else:
        assert automatic.confirmation_only


@pytest.mark.parametrize("protection", ["wholly_unpaid", "paid_or_linked", "manual_amount", "root_closed"])
def test_existing_client_close_refund_owner_preserves_paid_and_manual_evidence(monkeypatch, protection):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from domains.client_finance.difference_resolution import ClientDifferenceConflict
    from infrastructure.mysql.client_difference_repository import MySqlClientDifferenceRepository
    from subsystems.client_finance.difference_resolution import ClientDifferenceCommand

    account_version = 2
    refund = SimpleNamespace(identity='subsidy-refund', kind='subsidy_return', direction='payable_to_client',
                             expected_ntd=12000, actual_ntd=0, remaining_ntd=12000, noncash_ntd=0)
    # A reversed prior payout has net paid=0 but must remain protected.
    cursor = Mock(rowcount=1)
    cursor.fetchone.side_effect = ({'aggregate_version': account_version}, {'case_no': 'PLAN-CASE'} if protection == 'root_closed' else None)
    cursor.fetchall.return_value = ({'obligation_identity': refund.identity, 'status': 'open',
                                     'amount_due_ntd': 12000, 'nominal': 12000,
                                     'has_history': protection == 'paid_or_linked',
                                     'amount_mode': 'manual' if protection == 'manual_amount' else None},)
    repository = MySqlClientDifferenceRepository(SimpleNamespace(cursor=lambda: nullcontext(cursor)))
    monkeypatch.setattr(repository, 'query', lambda _: SimpleNamespace(items=(refund,), version=account_version))
    command = ClientDifferenceCommand('PLAN-CASE', refund.identity, 'close_refund', None, '',
                                      account_version, 'unpaid-close', 'admin:1')
    if protection != "wholly_unpaid":
        code = ('historical_case_already_settled' if protection == 'root_closed'
                else 'subsidy_return_already_has_payment_or_disposition')
        with pytest.raises(ClientDifferenceConflict, match=code):
            repository.apply(command)
        assert not any(c.args[0].startswith('UPDATE') for c in cursor.execute.call_args_list)
    else:
        repository.apply(command)
        mutations = [(c.args[0], c.args[1]) for c in cursor.execute.call_args_list
                     if c.args[0].startswith(('UPDATE', 'INSERT', 'DELETE'))]
        assert [sql.split()[1] for sql, _ in mutations] == ['client_obligations', 'client_finance_accounts']
        assert mutations[0][1] == (0, 'settled', 3, refund.identity, 'PLAN-CASE')


@pytest.mark.parametrize('protection', ['verified_self_pay', 'posted_subsidy', 'amount_conflict'])
def test_protected_advance_refund_only_changes_the_unposted_subsidy_branch(monkeypatch, protection):
    """22A: preserve posted receipts while bringing forward an eligible, unposted refund."""
    from contextlib import nullcontext
    from datetime import date
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import Mock
    from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
    from infrastructure.mysql import (
        accounting_workspace_repository, client_difference_repository, payroll_installments,
        staff_payout_repository, subsidy_confirmation_repository,
    )
    from subsystems.finance_import.accounting_workspace import AccountingConflict
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem, StaffFundingPortion

    state, workspace = _plan_workspace()
    workspace.save_subsidy_plan('PLAN-CASE', 'split', 0, 'split', 'admin:1')
    staff = StaffAccountingItem(
        'payable', 'payable', '服務薪資', '合成月嫂', 36000, 36000, True, '1', '2026-10-15', settled=True,
        funding_portions=(
            StaffFundingPortion('client', 35000 if protection == 'amount_conflict' else 36000,
                               date(2026, 10, 15), None, None),
            StaffFundingPortion('subsidy', 12000, date(2026, 11, 15), None, None),
        ),
    )
    fact = SimpleNamespace(
        case_no='PLAN-CASE', subsidy_ntd=12000, staff_receivable_ntd=36000, scheme_case_total_ntd=36000,
        full_subsidy_eligibility=False, historical_marker=None, subsidy_plan=state.subsidy_plan('PLAN-CASE'),
        reconciled_subsidy_evidence=ReconciledSubsidyEvidence((('receipt:1', 36000),), (), (), False, False),
        staff_items=(staff,), client_items=(),
    )
    workspace.query = lambda *_a, **_kw: fact
    cursor = Mock()
    cursor.fetchone.side_effect = lambda: (
        {"retained": 36000} if "AS retained" in cursor.execute.call_args.args[0] else {"effective_total": 36000}
    )
    cursor.fetchall.return_value = ()
    cursor.rowcount = 1
    connection = SimpleNamespace(cursor=lambda: nullcontext(cursor))
    monkeypatch.setattr(accounting_workspace_repository, 'build_accounting_workspace', lambda *_a, **_kw: workspace)
    monkeypatch.setattr(accounting_workspace_repository, 'query_subsidy_payable_handoff',
                        lambda *_a, **_kw: SimpleNamespace(service_completed=True, client_subsidy_reason=None))
    monkeypatch.setattr(payroll_installments, 'query_subsidy_completion_date', lambda *_a, **_kw: date(2026, 9, 10))
    monkeypatch.setattr(subsidy_confirmation_repository, '_subsidy_plan_freeze_state', lambda *_a, **_kw: True)
    protected = protection == 'posted_subsidy'
    monkeypatch.setattr(subsidy_confirmation_repository, '_only_self_pay_funding',
                        lambda *_a, **_kw: not protected, raising=False)
    monkeypatch.setattr(staff_payout_repository, '_funding_settlements',
                        lambda *_a: ({'client': 36000, 'subsidy': 0}, False))
    persist_refund = Mock()
    general_refund = Mock(side_effect=AssertionError('do not recalculate ordinary refund'))
    monkeypatch.setattr(subsidy_confirmation_repository, 'persist_confirmed_refund', persist_refund)
    monkeypatch.setattr(client_difference_repository, 'reconcile_refund_at_service_completion', general_refund)
    workspace.subsidy_plan_preview = partial(subsidy_confirmation_repository.preview_manual_subsidy_plan, connection)
    workspace.subsidy_plan_apply = partial(subsidy_confirmation_repository.apply_manual_subsidy_plan, connection)

    preview = workspace.preview_subsidy_plan('PLAN-CASE', 'advance', 1)
    assert not persist_refund.called
    assert not any(call.args[0].startswith('DELETE') for call in cursor.execute.call_args_list)
    if protection != 'verified_self_pay':
        assert preview.blocker == 'subsidy_confirmation_plan_conflict'
        assert not preview.payables
        return
    assert preview.blocker is None and not preview.confirmation_only
    assert preview.manual_adjustment_reminder and preview.refund_plan.amount.amount == 12000
    with pytest.raises(AccountingConflict, match='subsidy_plan_preview_changed'):
        workspace.save_subsidy_plan('PLAN-CASE', 'advance', 1, 'stale', 'admin:1', 'a'*64)
    assert not persist_refund.called
    workspace.save_subsidy_plan('PLAN-CASE', 'advance', 1, 'apply', 'admin:1', preview.fingerprint.value)
    workspace.save_subsidy_plan('PLAN-CASE', 'advance', 1, 'apply', 'admin:1', preview.fingerprint.value)
    persist_refund.assert_called_once()
    deletes = [call.args for call in cursor.execute.call_args_list if call.args[0].startswith('DELETE')]
    assert len(deletes) == 1 and "funding_kind='subsidy'" in deletes[0][0]
    assert deletes[0][1] == ('payable', 12000, date(2026, 11, 15))
    general_refund.assert_not_called()


@pytest.mark.parametrize(
    ('subsidy', 'evidence_kind', 'second_received', 'expected_stage', 'no_subsidy', 'conflict'),
    [
        (0, None, 5000, 'settled', True, False),
        (0, None, 0, 'second', True, False),
        (12000, None, 5000, 'scheme', False, False),
        (None, None, 5000, 'scheme', False, False),
        (0, 'refund', 5000, 'scheme', False, True),
        (0, 'payout', 5000, 'scheme', False, True),
        (0, 'installment', 5000, 'scheme', False, True),
        (0, 'coverage', 5000, 'scheme', False, True),
    ],
)
def test_zero_subsidy_collection_follows_cash_stages_and_keeps_conflicts_visible(
    subsidy, evidence_kind, second_received, expected_stage, no_subsidy, conflict,
):
    """22A §2.2 SCHEME-ZERO-01: zero subsidy skips scheme setup, not original obligations or conflicting evidence."""
    from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem, ClientCasePaymentTerms
    from subsystems.finance_import.case_list_accounting import resolve_case_collection

    items = tuple(
        ClientAccountingItem(
            stage, 'receivable', stage, '客戶', 5000, received, received > 0, 'v1', None,
            payment_stage=stage, subsidy_covered_ntd=5000 if stage == 'second' and evidence_kind == 'coverage' else 0,
        )
        for stage, received in (('deposit', 5000), ('first', 5000), ('second', second_received))
    )
    if evidence_kind == 'refund':
        items += (ClientAccountingItem('refund', 'payable', '補助退款', '客戶', 12000, 0, False, 'v1', None,
                                       obligation_type='subsidy_return'),)
    view = resolve_case_collection(
        items, ClientCasePaymentTerms(), has_client_cash=True,
        staff_total=14000, subsidy=subsidy, gross_total=15000, arrangement=None, plan=None,
        evidence=ReconciledSubsidyEvidence(staff_payouts=('payout',) if evidence_kind == 'payout' else ()),
        **({'has_staff_subsidy_installments': True} if evidence_kind == 'installment' else {}),
    )

    assert view.collection_progress.stage == expected_stage
    assert view.collection_progress.no_subsidy_required is no_subsidy
    assert view.ongoing_completed is (expected_stage == 'settled')
    assert view.conflict is conflict
    assert view.scheme_reason == ('zero_subsidy_funding_conflict' if conflict else None)


@pytest.mark.parametrize('scheme', ('split', 'advance', 'direct'))
def test_zero_subsidy_plan_preview_and_save_cannot_add_an_event(monkeypatch, scheme):
    """22A §2.2 SCHEME-ZERO-01: no plan event, subsidy installment or refund is written for a clean zero case."""
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import Mock

    from domains.finance_import.statement_archive import CollectionProgress
    from infrastructure.mysql import (
        accounting_workspace_repository, client_subsidy_obligation_writer, subsidy_confirmation_repository,
    )
    from subsystems.finance_import.accounting_workspace import ArrangementNotReady

    state, workspace = _plan_workspace()
    workspace.query = lambda *_a, **_kw: SimpleNamespace(
        collection_progress=CollectionProgress('deposit', False, no_subsidy_required=True),
        subsidy_ntd=0, staff_receivable_ntd=14000,
    )
    monkeypatch.setattr(accounting_workspace_repository, 'build_accounting_workspace', lambda _: workspace)
    # A split confirmation may acquire the owner locks before reading the
    # fresh zero-subsidy facts. No writer may be reached after this read.
    owner_lock = Mock(return_value=False)
    monkeypatch.setattr(client_subsidy_obligation_writer, "lock_subsidy_coverage_account", owner_lock)
    from contextlib import nullcontext
    owner_cursor = object()
    repo = SimpleNamespace(cursor=Mock(return_value=nullcontext(owner_cursor)))
    workspace.subsidy_plan_preview = partial(subsidy_confirmation_repository.preview_manual_subsidy_plan, repo)
    workspace.subsidy_plan_apply = partial(subsidy_confirmation_repository.apply_manual_subsidy_plan, repo)

    proposal = workspace.preview_subsidy_plan('PLAN-CASE', scheme, 0)
    assert proposal.blocker == 'subsidy_plan_not_required'
    assert not proposal.payables and not proposal.installments and proposal.refund_plan is None
    with pytest.raises(ArrangementNotReady, match='subsidy_plan_not_required'):
        workspace.save_subsidy_plan('PLAN-CASE', scheme, 0, 'confirm', 'admin:1', proposal.fingerprint.value)
    if scheme == "split":
        repo.cursor.assert_called_once_with()
        owner_lock.assert_called_once_with(owner_cursor, "PLAN-CASE")
    else:
        repo.cursor.assert_not_called()
        owner_lock.assert_not_called()
    repo.cursor.reset_mock()
    with pytest.raises(ArrangementNotReady, match='subsidy_plan_not_required'):
        subsidy_confirmation_repository.apply_manual_subsidy_plan(repo, proposal, 'admin:1', 'direct-writer')
    assert not state.events
    assert state.rollbacks == 1
    repo.cursor.assert_not_called()


@pytest.mark.parametrize("proof", ("verified", "blocked", "missing"))
def test_monthly_advance_staff_root_requires_matching_payout_proof(monkeypatch, proof):
    from dataclasses import replace
    from domains.staff_payables.subsidy_handoff import SubsidyPayableHandoff
    from infrastructure.mysql import accounting_workspace_repository
    from infrastructure.mysql.accounts_payable_export_sources import query_verified_unsplit_advance_bank
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem

    query, today = _monthly_query()
    original_query = query.case_query
    staff = StaffAccountingItem("payroll:adv", "payable", "薪資", "staff", 7000, 0, False, "1", "2027-01-15")
    other_staff = replace(staff, identity="payroll:adv:second")
    calls = []

    def case_query(case_no):
        case = original_query(case_no)
        if case_no == "S2":
            return replace(case, client_items=(), staff_items=(staff, other_staff), subsidy_ntd=1200, scheme="advance",
                           subsidy_pending_reason="synthetic unresolved" if proof == "blocked" else None)
        return case

    def handoff(_connection, case_no):
        calls.append(case_no)
        if proof == "missing":
            raise LookupError("synthetic case handoff missing")
        return SubsidyPayableHandoff(
            "advance", True, True, 1200, False, confirmed=True,
            staff_subsidy_reason="synthetic unresolved" if proof == "blocked" else None,
        )

    monkeypatch.setattr(accounting_workspace_repository, "query_subsidy_payable_handoff", handoff)
    query.case_query = case_query
    query.advance_route = lambda key: query_verified_unsplit_advance_bank(None, key)
    query.receivables(None, "subsidy")
    assert calls == []
    report = query.query("2027-01", "2027-01", "subsidy", today=today)
    row = report.rows[0]
    payable = [item for item in row.items if item.direction == "payable"]
    assert [item.identity for item in payable] == ["payroll:adv", "payroll:adv:second"]
    assert all(item.payout_account == ("sinopac" if proof == "verified" else None) for item in payable)
    assert row.expected_out_ntd == row.remaining_out_ntd == 14000
    assert row.sinopac_out_ntd == (14000 if proof == "verified" else 0)
    assert row.taishin_out_ntd == 0
    assert calls == ["S2"]  # One authoritative query per eligible case, not per payroll row.


def test_monthly_keeps_historical_marker_payables_while_excluding_receivables_and_prior():
    from dataclasses import replace
    from datetime import date
    from subsystems.client_finance.case_accounting_query import ClientAccountingItem
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem, StaffFundingPortion

    query, today = _monthly_query()
    original_query = query.case_query
    hist_receivable = ClientAccountingItem("h-recv", "receivable", "舊應收", "client", 5000, 0, False, "1", "2026-09-15")
    hist_subsidy_return = ClientAccountingItem(
        "h-sub-ret", "payable", "補助款退還", "client", 12000, 0, False, "1", "2027-01-15", obligation_type="subsidy_return"
    )
    hist_staff = StaffAccountingItem(
        "h-staff", "payable", "薪資", "staff", 42000, 42000, True, "1", "2027-01-15",
        funding_portions=(StaffFundingPortion("subsidy", 42000, date(2027, 1, 15), 42000, 0),),
    )

    def case_query(case_no):
        case = original_query(case_no)
        if case_no == "H1":
            return replace(case, client_items=(hist_receivable, hist_subsidy_return), staff_items=(hist_staff,))
        return case

    visited = []
    query.case_query = lambda key: (visited.append(key), case_query(key))[1]
    assert all(item.case_no != "H1" for item in query.receivables(None, "subsidy").items)
    assert "H1" not in visited  # Exclude before loading the full historical workspace.
    report = query.query("2027-01", "2027-01", "subsidy", today=date(2027, 1, 20))
    row = report.rows[0]
    payables = {item.identity: item for item in row.items if item.direction == "payable"}
    receivables = [item for item in row.items if item.direction == "receivable"]
    assert set(payables) == {"h-sub-ret", "h-staff:portion:subsidy"}
    assert payables["h-sub-ret"].payout_account == "taishin"
    assert payables["h-staff:portion:subsidy"].payout_account == "taishin"
    assert payables["h-staff:portion:subsidy"].remaining_ntd == 0
    assert receivables == []
    assert report.prior_overdue_receivable_count == 0


def test_monthly_forecasts_in_service_staff_payable_only_when_no_formal_staff_obligations():
    from dataclasses import replace
    from datetime import date
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem

    query, _ = _monthly_query()
    original_query = query.case_query
    original_source = query.source

    class ForecastSource:
        forecast_calls = 0
        def __getattr__(self, name):
            return getattr(original_source, name)

        def case_categories(self):
            return {**original_source.case_categories(), "FUTURE-ONLY": "subsidy", "DIRECT-ONLY": "subsidy", "UNKNOWN-ONLY": "subsidy"}

        def in_service_forecast_ends(self, start, end):
            self.forecast_calls += 1
            return {case_no: date(2026, 12, 31) for case_no in ("FUTURE-ONLY", "DIRECT-ONLY", "UNKNOWN-ONLY", "S2")}

    query.source = ForecastSource()
    formal_staff = StaffAccountingItem("payroll:formal", "payable", "薪資", "staff", 30000, 0, False, "1", "2027-01-15")
    forecast_seen = set()

    def case_query(case_no):
        if case_no.endswith("-ONLY"):
            forecast_seen.add(case_no)
            return replace(original_query("S1"), case_no=case_no, client_items=(), staff_items=(), staff_receivable_ntd=24000,
                           subsidy_ntd=12000, scheme={"FUTURE-ONLY": "advance", "DIRECT-ONLY": "direct", "UNKNOWN-ONLY": "unknown"}[case_no])
        case = original_query(case_no)
        if case_no == "S2":
            return replace(case, client_items=(), staff_items=(formal_staff,), staff_receivable_ntd=30000, subsidy_ntd=0)
        return replace(case, client_items=(), staff_items=())

    query.case_query = case_query
    query.receivables(None, "subsidy")
    assert query.source.forecast_calls == 0 and forecast_seen == set()
    row = query.query("2027-01", "2027-01", "subsidy", today=date(2026, 12, 18)).rows[0]
    assert query.source.forecast_calls == 1
    assert [item.identity for item in row.items if item.direction == "payable"] == ["payroll:formal"]
    assert (row.expected_out_ntd, row.remaining_out_ntd, row.sinopac_out_ntd, row.taishin_out_ntd) == (30000, 30000, 30000, 0)
    assert len(row.forecast_items) == 1
    forecast = row.forecast_items[0]
    assert (forecast.identity, forecast.label, forecast.due_date, forecast.expected_ntd, forecast.payout_account) == (
        "forecast-staff:FUTURE-ONLY", "月嫂付款（預估）", "2027-01-15", 24000, None,
    )


    from api.dependencies.finance_import import get_monthly_accounting_query
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_monthly_accounting_query] = lambda: query
    with TestClient(app) as client:
        params = {"start_month": "2027-01", "end_month": "2027-01", "category": "subsidy"}
        response = client.get("/accounting/monthly", params=params)
        assert response.status_code == 200
        assert response.json()["data"]["rows"][0]["forecast_items"][0]["identity"] == forecast.identity
        export = client.get("/accounting/monthly/export", params=params)
        assert export.status_code == 200
        book = load_workbook(BytesIO(export.content), data_only=True)
        assert book["月度摘要"]["F2"].value == 30000
        assert book["月度摘要"]["I2"].value == 30000
        assert book["應付明細（出）"]["I2"].value == 30000
        assert book["應付明細（出）"].max_row == 3
        assert any("保留正式應付" in str(cell) for row in book["月度摘要"].values for cell in row)


def test_monthly_forecast_source_only_bounds_prior_service_months():
    import sqlite3
    from datetime import date
    from types import SimpleNamespace
    from infrastructure.mysql.monthly_accounting_repository import MySqlMonthlyAccountingSource

    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE orders (case_no TEXT, status TEXT, actual_end_date TEXT, end_date TEXT);
            CREATE TABLE staff_obligations (case_no TEXT, status TEXT);
            CREATE TABLE staff_schedule (case_no TEXT, work_date TEXT, effective_marker INTEGER, is_work_day INTEGER);
            INSERT INTO orders VALUES
              ('SYN-EXTENDED', '服務中', NULL, '2026-12-31'),
              ('SYN-ACTUAL', '服務中', '2026-12-31', '2027-01-04'),
              ('SYN-EXPIRED-SCHEDULE', '服務中', NULL, '2026-12-30'),
              ('SYN-OBLIGATION', '服務中', NULL, '2026-12-31'),
              ('SYN-FINISHED', '訂單完成', NULL, '2026-12-31');
            INSERT INTO staff_schedule VALUES
              ('SYN-EXTENDED', '2027-01-02', 1, 1),
              ('SYN-ACTUAL', '2027-01-04', 1, 1),
              ('SYN-EXPIRED-SCHEDULE', '2027-01-06', 0, 1),
              ('SYN-EXPIRED-SCHEDULE', '2027-01-05', 1, 0);
            INSERT INTO staff_obligations VALUES ('SYN-OBLIGATION', 'open');
        """)
        queries = []
        class Cursor:
            def __enter__(self): return self
            def __exit__(self, *_): return None
            def execute(self, sql, params):
                queries.append((sql, params))
                self.result = db.execute(sql.replace("%s", "?"), tuple(value.isoformat() for value in params))
            def fetchall(self): return self.result.fetchall()

        source = MySqlMonthlyAccountingSource(SimpleNamespace(cursor=Cursor))
        assert source.in_service_forecast_ends(date(2027, 1, 1), date(2027, 1, 1)) == {
            "SYN-ACTUAL": date(2026, 12, 31), "SYN-EXPIRED-SCHEDULE": date(2026, 12, 30),
        }
        assert source.in_service_forecast_ends(date(2027, 2, 1), date(2027, 2, 1)) == {
            "SYN-EXTENDED": date(2027, 1, 2),
        }
        assert queries[0][1] == (date(2026, 12, 1), date(2026, 12, 31))
        assert queries[1][1] == (date(2027, 1, 1), date(2027, 1, 31))
        assert all("LIMIT" not in sql for sql, _ in queries)


def test_monthly_payables_include_qualified_cases_beyond_one_page_without_double_counting():
    from dataclasses import replace
    from datetime import date
    from subsystems.staff_payables.case_accounting_query import StaffAccountingItem

    query, _ = _monthly_query()
    base = query.case_query("S1")
    cases = tuple(f"SYN-MONTH-{i:03d}" for i in range(125))
    query.source.case_categories = lambda: {key: "non_citizen" for key in cases}
    query.source.reporting_cases = lambda *_: (*cases, cases[-1])
    query.source.historical_markers = lambda: ()
    query.source.bank_facts = lambda *_: ()
    query.source.recognitions = lambda *_: ()
    loaded = []
    def case_query(case_no):
        loaded.append(case_no)
        return replace(base, case_no=case_no, client_items=(), subsidy_ntd=0, staff_items=(
            StaffAccountingItem(f"synthetic:{case_no}", "payable", "薪資", "staff", 1200, 400, False, "1", "2027-01-15"),
        ))
    query.case_query = case_query
    row = query.query("2027-01", "2027-01", "all", today=date(2027, 1, 31)).rows[0]
    assert tuple(loaded) == cases
    assert {item.case_no for item in row.items} == set(cases)
    assert len(row.items) == 125
    assert (row.expected_out_ntd, row.paid_ntd, row.remaining_out_ntd, row.sinopac_out_ntd) == (150000, 50000, 100000, 100000)

@pytest.mark.parametrize("identity,label", [
    ("client-correction:synthetic", "更正差額"),
    ("client-cancellation:synthetic", "取消結算補收"),
    ("adjustment:synthetic", "帳務調整"),
])
def test_adjustment_labels_agree_in_case_query_and_statement_export(identity, label):
    from infrastructure.mysql.client_payments_query_repository import query_case_accounting
    from infrastructure.mysql.finance_statement_archive_repository import format_export_purpose

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, _):
            if "FROM client_obligations o" in sql:
                self.rows = [{
                    "obligation_identity": identity, "obligation_type": "adjustment",
                    "direction": "receivable_from_client", "due_date": "2099-01-01", "status": "open",
                    "amount_due_ntd": 4000, "projection_version": 2, "after_amount_ntd": 4800,
                    "account_version": 3, "client_name": "Synthetic", "confirmation_kind": None,
                    "historical_event": None,
                }]
            elif "HAVING unallocated_ntd>0" in sql:
                self.rows = []
            elif "FROM client_ledger_entries l" in sql:
                self.rows = [{"id": 1, "entry_type": "receipt", "occurred_on": "2026-11-03",
                              "reversal_of_entry_id": None, "reversed_type": None, "obligation_identity": identity,
                              "amount_ntd": 800, "format_id": "sinopac"}]
            else:
                self.rows = []
        def fetchall(self): return self.rows

    class Connection:
        def cursor(self): return Cursor()

    (item,), (receipt,) = query_case_accounting(Connection(), "case")
    assert item.payment_stage is None
    assert item.expected_ntd == 4800 and item.actual_ntd == 800 and item.remaining_ntd == 4000
    assert receipt.item_identity == identity
    assert item.label == label
    assert format_export_purpose("sinopac", [{"proof_source": "client_ledger", "entry_type": "receipt",
                                               "obligation_type": "adjustment", "item_identity": identity}]) == label
