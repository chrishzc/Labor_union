from types import SimpleNamespace
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from api.dependencies import admin_auth
from api.dependencies.service_start import get_service_start_application
from api.routes import service_start,matching_schedule_confirmation
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.line.message_preview_samples import current_message_sample


def test_legacy_leave_dates_refuse_new_mutations_but_replay_saved_commands():
    from datetime import date
    from unittest.mock import MagicMock
    from fastapi import HTTPException
    from infrastructure.mysql.service_start_repository import MySqlServiceStartRepository
    from subsystems.scheduling.service_start_workflow import ServiceStartWorkflow

    repository, arrangement, units = MagicMock(), MagicMock(), MagicMock()
    application = ServiceStartWorkflow(repository, arrangement, units)
    repository.command_replay.return_value = None
    repository.request.return_value = {'execution_dates': {'kind': 'leave-v1'}, 'status': 'substitute_required'}
    repository.require_handover_command.side_effect = lambda *args, **kwargs: (
        MySqlServiceStartRepository.require_handover_command(repository, *args, **kwargs)
    )
    args = (41, date(2026, 11, 17), 3, "admin", "existing-key")
    with pytest.raises(HTTPException) as blocked:
        service_start.call(lambda: application.save_dates(*args))
    assert blocked.value.status_code == 410
    assert blocked.value.detail["error"]["code"] == "leave_substitute_dates_retired"
    repository.require_joined_candidate.assert_not_called()
    arrangement.apply.assert_not_called()
    units.return_value.__enter__.return_value.commit.assert_not_called()
    repository.command_replay.return_value = 41
    assert application.save_dates(*args) is repository.view.return_value
    repository.request.return_value['status'] = 'applied'
    assert application.save_dates(*args) is repository.view.return_value
    repository.require_joined_candidate.assert_not_called()
    arrangement.apply.assert_not_called()
    units.return_value.__enter__.return_value.commit.assert_not_called()


@pytest.mark.parametrize('role,status',[('line_manager',200),('staff',403),('line_viewer',200)])
def test_union_capability_allows_current_operations_and_rejects_other_audiences(role,status):
 app=FastAPI();app.include_router(service_start.router)
 app.dependency_overrides[admin_auth.require_admin]=lambda:AdminPrincipal(1,'synthetic','測試',role)
 app.dependency_overrides[get_service_start_application]=lambda:SimpleNamespace(todos=lambda *_:((),0))
 with TestClient(app) as http:assert http.get('/api/v1/scheduling/service-start/todos').status_code==status


def test_retired_confirmation_api_has_no_mutation():
 app=FastAPI();app.include_router(matching_schedule_confirmation.router)
 app.dependency_overrides[admin_auth.require_line_matching_override]=lambda:AdminPrincipal(1,'synthetic','測試','line_manager')
 from api.dependencies.matching_schedule_confirmation import get_matching_schedule_confirmation_workflow
 app.dependency_overrides[get_matching_schedule_confirmation_workflow]=lambda:object()
 with TestClient(app) as http:
  response=http.post('/api/v1/orders/CASE/matching-plans/1/schedule-confirmation/send',headers={'Idempotency-Key':'synthetic'})
  assert response.status_code==410


def test_public_preview_uses_current_buttons_and_buttonless_result():
 inquiry,_=current_message_sample('service-start-inquiry');result,_=current_message_sample('service-start-result')
 assert [button['action']['label'] for button in inquiry['contents']['footer']['contents']]==['願意代班','無法代班']
 assert result['type']=='text' and '服務日期安排' in result['text']
 assert 'action' not in result and '確認' not in result['text']


@pytest.mark.parametrize('status,visible',[(s,s in ('洽談中','訂單成立','服務中')) for s in
 ('待補件','洽談中','訂單成立','服務中','訂單取消','訂單完成','歷史訂單－未服務','歷史訂單－服務中','歷史訂單－服務完成','歷史訂單－帳務完成')])
def test_pending_service_todos_only_include_cases_the_apply_can_handle(status,visible):
 import sqlite3
 from infrastructure.mysql.service_start_repository import MySqlServiceStartRepository
 c=sqlite3.connect(':memory:');c.row_factory=sqlite3.Row;c.create_function('JSON_UNQUOTE',1,lambda value:value)
 c.executescript('CREATE TABLE orders(case_no TEXT,status TEXT); CREATE TABLE scheduling_service_start_requests(id INTEGER,case_no TEXT,status TEXT,execution_dates TEXT,staff_id INTEGER,segment_id INTEGER,assignment_id INTEGER);')
 c.execute('INSERT INTO orders VALUES(?,?)',('CASE',status))
 c.executemany('INSERT INTO scheduling_service_start_requests VALUES(?,?,?,?,?,NULL,NULL)', [
    (1,'CASE','substitute_required',None,1),
    (2,'CASE','substitute_required','{"kind":"leave-v1"}',1),
    (3,'CASE','substitute_required','{"kind":"handover-v1"}',1),
    (4,'CASE','applied','{"kind":"handover-v1"}',1),
 ])
 class Cursor:
  def __enter__(self):self.cursor=c.cursor();return self
  def __exit__(self,*args):self.cursor.close()
  def execute(self,sql,params=()):
   assert sql.lstrip().upper().startswith('SELECT');self.cursor.execute(sql.replace('%s','?').replace('<=>',' IS '),params)
  def fetchone(self):return dict(self.cursor.fetchone())
  def fetchall(self):return [dict(r) for r in self.cursor.fetchall()]
 repo=MySqlServiceStartRepository(SimpleNamespace(cursor=Cursor));repo.view=lambda identity:identity
 items,total=repo.todos(1,1,'CASE')
 assert items==((3,) if visible else ()) and total==int(visible)
 assert repo.todos(2,1,'CASE')==((),int(visible))
 c.close()
@pytest.mark.parametrize('service_type',[None,'','   '])
def test_missing_service_type_is_a_typed_block_before_schedule_or_finance_writes(service_type):
 from fastapi import HTTPException
 from api.routes.service_start import call
 from infrastructure.mysql.service_start_arrangement import MySqlServiceStartArrangement
 from types import SimpleNamespace
 class Cursor:
  def __enter__(self):return self
  def __exit__(self,*args):return False
  def execute(self,sql,params):
   assert sql.lstrip().startswith('SELECT')
   self.sql=sql
  def fetchall(self):
   return [{'id':1,'staff_id':1,'segment_order':1,'service_days':6}] if 'COUNT(day.id)' in self.sql else []
  def fetchone(self):
   if 'FROM precontract_service_commitments' in self.sql:
    return {'id':1,'matching_plan_id':1,'terminal_event_id':None}
   return {'service_type':service_type}
 repository=SimpleNamespace(connection=SimpleNamespace(cursor=Cursor))
 arrangement=MySqlServiceStartArrangement(repository,None,None,None,None)
 with pytest.raises(HTTPException) as caught:
  call(lambda:arrangement._initial({'plan_id':1,'case_no':'CASE','id':1,'execution_dates':None},None,None,None,'original-key'))
 assert caught.value.status_code==409
 assert caught.value.detail['error']['code']=='service_start_service_type_required'
 assert '服務方式' in caught.value.detail['error']['message']


@pytest.mark.parametrize('proof,paid,completed,reconfirmed,future,expected', [
    (True, False, True, True, False, True),
    (False, True, True, True, False, True),
    (False, False, True, True, False, False),
    (True, False, True, True, True, False),
    (True, False, False, True, False, False),
    (True, False, True, False, False, False),
])
def test_service_day_uses_locked_deposit_exemption_without_fabricating_payment(
    monkeypatch, proof, paid, completed, reconfirmed, future, expected,
):
    from contextlib import nullcontext
    from datetime import date, datetime, time
    from unittest.mock import Mock
    from domains.client_finance.reconciliation import PaymentStage
    from domains.orders.lifecycle import OrderLifecycleRootFacts, OrderLifecycleStatus
    from domains.orders.terms import OrderTerms, ServiceTimeTerms
    from domains.scheduling.generation import EffectiveAssignmentSegment, SchedulingGenerationFacts
    from shared_kernel.clock import TAIPEI_TIME_ZONE
    from shared_kernel.money import MoneyNTD
    import infrastructure.mysql.service_start_lifecycle_repository as module

    first, last = date(2030, 1, 1), date(2030, 1, 2)
    terms = OrderTerms(first, 2, 4, MoneyNTD(0), ServiceTimeTerms(time(9), time(13), 0))
    obligations = ((SimpleNamespace(
        payment_stage=PaymentStage.DEPOSIT, formal_history_exists=True,
        net_settled_amount=MoneyNTD(2400), contracted_amount=MoneyNTD(2400),
    ),) if paid else ())
    finance = SimpleNamespace(
        case_no='EXEMPT-START', existing_obligations=obligations,
        payment_terms=SimpleNamespace(deposit_service_days=5),
        deposit_gate_override_active=False, open_nonstage_obligation_count=0,
    )
    facts = SimpleNamespace(
        lifecycle=OrderLifecycleRootFacts('EXEMPT-START', OrderLifecycleStatus.ESTABLISHED,
            completed, first, reconfirmed, False, False),
        order=SimpleNamespace(terms=terms, version=4), client_finance=finance,
        scheduling=SchedulingGenerationFacts('EXEMPT-START', 1, 1, (
            EffectiveAssignmentSegment(1, 9, 1, 2, first, last, (first, last)),
        )),
    )
    cursor, order = object(), {'case_no': 'EXEMPT-START'}
    monkeypatch.setattr(module, 'preflight_staff_ids', lambda *_: (9,))
    monkeypatch.setattr(module, 'load_locked_facts', lambda *_: facts)
    select = Mock(return_value=order)
    deposit = Mock(return_value=proof)
    monkeypatch.setattr(module, 'select_order', select)
    monkeypatch.setattr(module, 'first_schedule_deposit_satisfied', deposit)
    writes = []
    monkeypatch.setattr(module, 'persist_order_lifecycle_impact', lambda _, command: writes.append(command))
    monkeypatch.setattr(module, 'persist_order_lifecycle_projection', lambda _, command: writes.append(command))
    original = module._existing_client_settlement(facts)
    repository = module.MySqlServiceStartLifecycleRepository(SimpleNamespace(cursor=lambda: nullcontext(cursor)))
    at = datetime(2029, 12, 31, tzinfo=TAIPEI_TIME_ZONE) if future else datetime(2030, 1, 1, tzinfo=TAIPEI_TIME_ZONE)

    assert repository.advance('EXEMPT-START', at) is expected

    if not paid and not future:
        select.assert_called_once_with(cursor, 'EXEMPT-START', lock=True)
        deposit.assert_called_once_with(cursor, order, lock=True)
    else:
        deposit.assert_not_called()
    assert len(writes) == (2 if expected else 0)
    if expected:
        assert writes[0] is writes[1]
        assert writes[0].candidate.after_status is OrderLifecycleStatus.IN_SERVICE
        if paid:
            assert writes[0].client_settlement_fingerprint == original.fingerprint
        else:
            assert writes[0].client_settlement_fingerprint != original.fingerprint
    assert finance.existing_obligations is obligations
    assert finance.payment_terms.deposit_service_days == 5
