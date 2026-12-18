from datetime import date


from domains.client_finance.reconciliation import (
    ClientObligation,
    IncomingBankFact,
    PaymentStage,
    ReconciliationStatus,
    build_reconciliation_candidate,
)
from shared_kernel.money import MoneyNTD
import pytest

from shared_kernel.errors import ErrorCategory
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.client_finance.reconciliation_workflow import (
    ClientReconciliationApplyRequest,
    ClientReconciliationError,
    ClientReconciliationFacts,
    ClientReconciliationWorkflow,
    ReconciliationSelection,
)


@pytest.mark.parametrize('amounts', [(9000,1000),(5000,5000)])
@pytest.mark.parametrize('missing_due', [False,True])
def test_combined_same_case_receipt_preview_apply_and_replay_preserve_each_source(amounts, missing_due):
    from datetime import date
    banks = tuple(IncomingBankFact(str(i),MoneyNTD(amount),None) for i,amount in enumerate(amounts,1))
    obligation = ClientObligation('first:CASE','CASE',MoneyNTD(10000),PaymentStage.FIRST,
                                  None if missing_due else date(2026,10,15))
    class Repository:
        version=0
        receipts={}
        entries=[]
        allocations=[]
        commits=0
        def load(self, selection, *, for_update):
            return ClientReconciliationFacts(self.version, banks if not self.entries else (),
                                              (obligation,) if not self.entries else ())
        def find_receipt(self,key): return self.receipts.get(key.value)
        def append_ledger_entries(self,candidate): self.entries.extend(banks)
        def append_allocations(self,candidate): self.allocations.extend(candidate.allocations)
        def update_projection(self,selection,version): self.version=version
        def append_orders_deposit_intent(self,candidate): pass
        def append_anomaly_intent(self,candidate): raise AssertionError('exact combined cash is not an anomaly')
        def save_receipt(self,key,receipt): self.receipts[key.value]=receipt
        def bind_apply_request(self,request): pass
        def clear_apply_request(self): pass
    repository=Repository()
    class Unit:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def commit(self):repository.commits+=1
    workflow=ClientReconciliationWorkflow(repository,Unit)
    selection=ReconciliationSelection('CASE',None,('1','2'),('first:CASE',))
    preview=workflow.preview(selection)
    assert preview.candidate.status is ReconciliationStatus.EXACT
    assert preview.candidate.blockers == ()
    assert preview.candidate.bank_total.amount == preview.candidate.obligation_total.amount == 10000
    assert repository.entries == repository.allocations == []
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from api.routes.client_receipt_reconciliation import router
    from api.dependencies.admin_auth import require_system_admin
    from api.dependencies.client_receipt_reconciliation import ClientReceiptReconciliationApplication, get_client_receipt_reconciliation_application
    application=ClientReceiptReconciliationApplication(repository,workflow)
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[require_system_admin]=lambda:SimpleNamespace(username='synthetic')
    app.dependency_overrides[get_client_receipt_reconciliation_application]=lambda:application
    base='/api/v1/orders/CASE/client-finance/receipt-reconciliation'
    body={'payment_stage':None,'finance_import_row_ids':[1,2],'obligation_identities':['first:CASE']}
    with TestClient(app) as client:
        response=client.post(base+'/preview',json=body)
        assert response.status_code==200,response.text
        payload=response.json()['data']
        assert payload['candidate']['status']=='exact'
        assert payload['preview_fingerprint']==preview.fingerprint.value
        assert repository.entries==repository.allocations==[]
        command={**body,'expected_account_version':0,'preview_fingerprint':payload['preview_fingerprint'],'reason':'合成同案合計足額'}
        headers={'Idempotency-Key':'combined','X-Correlation-ID':'combined'}
        applied=client.post(base+'/apply',json=command,headers=headers)
        assert applied.status_code==200,applied.text
        receipt=applied.json()['data']
        assert receipt['status']==payload['candidate']['status']
        assert receipt['ledger_entry_count']==2
        replay=client.post(base+'/apply',json=command,headers=headers)
        assert replay.status_code==200 and replay.json()['data']==receipt
    assert repository.allocations == list(preview.candidate.allocations)
    assert [(entry.identity,entry.amount.amount) for entry in repository.entries] == [('1',amounts[0]),('2',amounts[1])]
    assert sum(item.amount.amount for item in repository.allocations) == 10000
    assert len(repository.entries)==2 and len(repository.allocations)==2
    assert repository.version==repository.commits==1
    assert obligation.due_date is None if missing_due else obligation.due_date == date(2026,10,15)


def test_client_receipt_overage_is_blocked_by_the_normal_action() -> None:
    candidate = build_reconciliation_candidate(_bank_facts(3000), _obligations(2500))

    assert candidate.status is ReconciliationStatus.REVIEW_REQUIRED
    assert candidate.blockers == ("client_receipt_overpaid",)
    assert candidate.allocations == ()


def test_client_receipt_overage_disposition_preserves_cash_and_creates_refund_amount() -> None:
    candidate = build_reconciliation_candidate(
        _bank_facts(3000),
        _obligations(2500),
        allow_overage_disposition=True,
    )

    assert candidate.status is ReconciliationStatus.OVERAGE
    assert candidate.bank_total == MoneyNTD(3000)
    assert sum(item.amount.amount for item in candidate.allocations) == 2500
    assert candidate.overage_amount == MoneyNTD(500)
    assert candidate.blockers == ("client_receipt_overpaid",)


def _bank_facts(amount: int) -> tuple[IncomingBankFact, ...]:
    return (IncomingBankFact("row-1", MoneyNTD(amount), PaymentStage.DEPOSIT),)


def _obligations(amount: int) -> tuple[ClientObligation, ...]:
    return (
        ClientObligation(
            "case-1:deposit",
            "case-1",
            MoneyNTD(amount),
            PaymentStage.DEPOSIT,
        ),
    )


def test_partial_receipt_requires_explicit_choice_and_preserves_unreceived_balance():
    normal = build_reconciliation_candidate(_bank_facts(9000), _obligations(10000))
    assert normal.status is ReconciliationStatus.REVIEW_REQUIRED
    assert normal.allocations == ()
    selected = build_reconciliation_candidate(_bank_facts(9000), _obligations(10000), allow_partial_receipt=True)
    assert selected.status is ReconciliationStatus.PARTIAL
    assert selected.bank_total.amount == 9000
    assert selected.obligation_total.amount - sum(a.amount.amount for a in selected.allocations) == 1000
    assert selected.settlement_identity != normal.settlement_identity
    assert selected.overage_amount.amount == 0


def test_two_same_case_bank_entries_can_be_reconciled_directly_by_their_total():
    banks = tuple(IncomingBankFact(str(i), MoneyNTD(value), PaymentStage.DEPOSIT) for i,value in enumerate((9000,1000)))
    candidate = build_reconciliation_candidate(banks, _obligations(10000))
    assert candidate.status is ReconciliationStatus.EXACT
    assert not candidate.blockers
    assert [a.amount.amount for a in candidate.allocations] == [9000,1000]


def test_case_level_preview_api_accepts_multiple_stages_without_a_phase_picker():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routes.client_receipt_reconciliation import router
    from api.dependencies.client_receipt_reconciliation import get_client_receipt_reconciliation_application
    from api.dependencies.admin_auth import require_system_admin
    from types import SimpleNamespace
    class Repository:
        def load(self, selection, *, for_update):
            return ClientReconciliationFacts(1,tuple(IncomingBankFact(str(identity),MoneyNTD(amount),selection.payment_stage) for identity,amount in ((9,9000),(10,1000))),tuple(ClientObligation(stage,'CASE',MoneyNTD(5000),PaymentStage(stage)) for stage in ('first','second')))
    workflow=ClientReconciliationWorkflow(Repository(),lambda:None)
    app=FastAPI();app.include_router(router)
    app.dependency_overrides[require_system_admin]=lambda:object()
    app.dependency_overrides[get_client_receipt_reconciliation_application]=lambda:SimpleNamespace(preview=workflow.preview)
    with TestClient(app) as client:
        response=client.post('/api/v1/orders/CASE/client-finance/receipt-reconciliation/preview',json={'finance_import_row_ids':[9,10],'obligation_identities':['first','second']})
    assert response.status_code==200
    assert response.json()['data']['candidate']['payment_stage'] is None
    assert response.json()['data']['candidate']['status']=='exact'


def test_overage_preview_and_apply_create_pending_refund_without_an_account() -> None:
    from unittest.mock import MagicMock, Mock
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routes.client_receipt_reconciliation import router
    from api.dependencies.client_receipt_reconciliation import ClientReceiptReconciliationApplication, get_client_receipt_reconciliation_application
    from api.dependencies.admin_auth import require_system_admin
    from types import SimpleNamespace

    repository = Mock()
    repository.load.return_value = ClientReconciliationFacts(
        1, (IncomingBankFact("9", MoneyNTD(3000), PaymentStage.DEPOSIT),), _obligations(2500)
    )
    repository.find_receipt.return_value = None
    repository.validate_overage_refund_recipient.side_effect = ValueError("client_refund_recipient_snapshot_missing")
    unit = MagicMock()
    unit.__enter__.return_value = unit
    workflow = ClientReconciliationWorkflow(repository, lambda: unit)
    application = ClientReceiptReconciliationApplication(repository, workflow)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_system_admin] = lambda: SimpleNamespace(username="synthetic")
    app.dependency_overrides[get_client_receipt_reconciliation_application] = lambda: application
    base = "/api/v1/orders/case-1/client-finance/receipt-reconciliation/overage"
    body = {"payment_stage": "deposit", "finance_import_row_ids": [9], "obligation_identities": ["case-1:deposit"]}
    with TestClient(app) as client:
        preview = client.post(base + "/preview", json=body)
        assert preview.status_code == 200, preview.text
        payload = preview.json()["data"]
        assert payload["candidate"]["status"] == "overage"
        assert payload["candidate"]["overage_amount"] == {"amount": 500}
        repository.append_ledger_entries.assert_not_called()
        repository.establish_overage_refund.assert_not_called()
        unit.commit.assert_not_called()

        request = {
            **body,
            "expected_account_version": payload["account_version"],
            "preview_fingerprint": payload["preview_fingerprint"],
            "reason": "多收另列退款",
        }
        headers = {"Idempotency-Key": "missing-account", "X-Correlation-ID": "missing-account"}
        applied = client.post(base + "/apply", json=request, headers=headers)
    assert applied.status_code == 200, applied.text
    assert applied.json()["data"]["status"] == "overage"
    candidate, version = repository.establish_overage_refund.call_args.args
    assert candidate.overage_amount == MoneyNTD(500)
    assert version == 2
    repository.append_ledger_entries.assert_called_once_with(candidate)
    repository.append_allocations.assert_called_once_with(candidate)
    unit.commit.assert_called_once()


@pytest.mark.parametrize("status,service_end,expected", [
    ("訂單完成", date(2026, 12, 4), date(2027, 1, 15)),
    ("訂單完成", None, None),
    ("訂單取消", date(2026, 12, 4), None),
    ("服務中", date(2026, 12, 4), None),
])
def test_new_receipt_overage_establishes_same_due_in_event_and_obligation(
    monkeypatch, status, service_end, expected,
):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from infrastructure.mysql import client_receipt_reconciliation_repository as receipts

    class Cursor:
        lastrowid = 17

        def __init__(self):
            self.calls = []

        def execute(self, sql, parameters):
            self.calls.append((sql, parameters))

        def fetchone(self):
            sql, parameters = self.calls[-1]
            assert "effective_end_date FROM orders" in sql and "MAX(due_work.work_date)" in sql
            assert parameters == ("SYN-OVERAGE-CASE",)
            eligible = ("訂單完成", "歷史訂單－服務完成", "歷史訂單－帳務完成")
            assert all(s in sql for s in eligible)
            return {"effective_end_date": service_end} if status in eligible else None

    cursor = Cursor()
    monkeypatch.setattr(receipts, "_mysql_cursor", lambda _: nullcontext(cursor))
    monkeypatch.setattr(receipts, "_child_key", lambda *args: "fixture-key")
    monkeypatch.setattr(receipts, "_insert_refund_recipient_snapshot", lambda *args, **kwargs: None)
    repo = receipts.MySqlClientReceiptReconciliationRepository(None)
    repo._request = SimpleNamespace(
        selection=SimpleNamespace(case_no="SYN-OVERAGE-CASE"),
        expected_account_version=SimpleNamespace(value=4),
        actor=SimpleNamespace(actor_id="fixture-admin"), reason="synthetic overage",
    )
    repo._ledger_entry_ids = {"fixture-bank": 4}
    repo._bank_metadata = {"fixture-bank": SimpleNamespace(row_id=3, amount_ntd=12500)}
    candidate = SimpleNamespace(
        status=receipts.ReconciliationStatus.OVERAGE,
        settlement_identity=SimpleNamespace(value="a" * 64),
        allocations=(SimpleNamespace(
            bank_fact_identity="fixture-bank", obligation_identity="fixture-deposit",
            amount=SimpleNamespace(amount=12000),
        ),),
    )
    repo.establish_overage_refund(candidate, 5)
    event, obligation, disposition = cursor.calls[1:]
    assert "INSERT INTO client_obligation_events" in event[0]
    assert "INSERT INTO client_obligations" in obligation[0]
    assert "INSERT INTO client_receipt_overage_dispositions" in disposition[0]
    assert event[1][2:4] == (500, expected)
    assert obligation[1][3:5] == (500, expected)
    assert disposition[1][4] == obligation[1][0] == event[1][0]
    assert disposition[1][5] == 500


def test_non_overage_does_not_enter_refund_establishment():
    from types import SimpleNamespace

    from infrastructure.mysql.client_receipt_reconciliation_repository import (
        MySqlClientReceiptReconciliationRepository,
    )

    # No request or connection is present; a normal balance must not enter the path.
    MySqlClientReceiptReconciliationRepository(None).establish_overage_refund(
        SimpleNamespace(status="ordinary-receipt"), 5,
    )
