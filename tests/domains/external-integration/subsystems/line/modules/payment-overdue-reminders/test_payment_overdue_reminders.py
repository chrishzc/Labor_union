"""
File: test_payment_overdue_reminders.py
Description: 驗證期別隔離、客戶私人推播、自訂文案與過期事實自動撤銷等手動催繳流程。
"""
from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Self
from unittest.mock import Mock
import json
import pytest
from domains.line.delivery import LineRecipient, LineRecipientType
from domains.line.identities import LineGroupId, LineUserId
from shared_kernel.identities import ActorContext
from subsystems.client_finance.overdue_payment_query import OverdueClientPayment
from subsystems.line.payment_overdue_reminders import (
    PaymentOverdueReminderApplication,PaymentOverdueReminderConflict,ReminderRecipient,payment_reference,reminder_text,
    payment_overdue_delivery_is_current,
)
from infrastructure.mysql.payment_overdue_reminder_repository import MySqlPaymentOverdueReminderRepository
from subsystems.line.message_copy_catalog import default_copy_templates

NOW=datetime(2032,5,10,16,tzinfo=timezone.utc)  # Taipei has entered May 11.
PAYMENT=OverdueClientPayment('CASE-1','deposit','case-1:deposit',3,7,date(2032,5,10),18000)


class Unit:
    def __init__(self):
        self.payment_overdue_reminders=SimpleNamespace(list=Mock(return_value=((),0)),payment=Mock(return_value=PAYMENT),
            existing=Mock(return_value=None),has_pending=Mock(return_value=False),
            recipient=Mock(return_value=ReminderRecipient(LineRecipient(LineRecipientType.USER,LineUserId('U'+'1'*32)),0)))
        self.delivery_tasks=SimpleNamespace(enqueue=Mock(return_value=SimpleNamespace(task_id=SimpleNamespace(value=1),status=SimpleNamespace(value='pending'))))
        self.audit=SimpleNamespace(append=Mock());self.commit=Mock()
    def __enter__(self):return self
    def __exit__(self,*args):return False


def test_query_uses_taipei_next_day_without_enqueue_or_commit():
    unit=Unit();app=PaymentOverdueReminderApplication(lambda:unit,lambda:NOW)
    assert app.list()==((),0)
    unit.payment_overdue_reminders.list.assert_called_once_with(date(2032,5,11),1,25)
    unit.delivery_tasks.enqueue.assert_not_called();unit.commit.assert_not_called()


def test_case_batch_isolates_read_failures_and_never_queues_or_commits():
    units=[]

    class CaseReadUnit:
        def __init__(self) -> None:
            def case_facts(case_no: str) -> tuple[object, ...]:
                if case_no=='CASE-2':raise RuntimeError('synthetic reminder read failure')
                return ()
            self.payment_overdue_reminders=SimpleNamespace(
                case_facts=Mock(side_effect=case_facts),
                history=Mock(return_value=()),has_pending=Mock(return_value=False))
            self.delivery_tasks=SimpleNamespace(enqueue=Mock())
            self.audit=SimpleNamespace(append=Mock())
            self.commit=Mock()
            units.append(self)
        def __enter__(self) -> Self:return self
        def __exit__(self, *_: object) -> bool:return False

    def unit_factory() -> CaseReadUnit:
        return CaseReadUnit()

    outcomes=PaymentOverdueReminderApplication(unit_factory,lambda:NOW).cases(('CASE-1','CASE-2','CASE-3'))

    assert [outcome.case_no for outcome in outcomes]==['CASE-1','CASE-2','CASE-3']
    assert outcomes[0].status=='success' and [row.case_no for row in outcomes[0].notices]==['CASE-1']*3
    assert outcomes[1].status=='error' and outcomes[1].error_code=='reminder_read_failed'
    assert outcomes[2].status=='success' and [row.case_no for row in outcomes[2].notices]==['CASE-3']*3
    for unit in units:
        unit.delivery_tasks.enqueue.assert_not_called()
        unit.audit.append.assert_not_called()
        unit.commit.assert_not_called()


@pytest.mark.parametrize('change',[
    {'case_no':'CASE-2'},{'payment_stage':'first'},{'projection_version':4},{'obligation_event_id':8},
    {'due_date':date(2032,5,12)},{'remaining_amount_ntd':19000},
])
def test_changed_selected_stage_snapshot_conflicts_without_task(change):
    unit=Unit();unit.payment_overdue_reminders.payment.return_value=replace(PAYMENT,**change)
    with pytest.raises(PaymentOverdueReminderConflict,match='payment_overdue_changed'):
        PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(PAYMENT,'key',ActorContext('union'))
    unit.delivery_tasks.enqueue.assert_not_called();unit.commit.assert_not_called()


@pytest.mark.parametrize('current',[None,replace(PAYMENT,remaining_amount_ntd=0)])
def test_cleared_or_missing_payment_never_enqueues(current):
    unit=Unit();unit.payment_overdue_reminders.payment.return_value=current
    with pytest.raises(PaymentOverdueReminderConflict):
        PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(PAYMENT,'key',ActorContext('union'))
    unit.delivery_tasks.enqueue.assert_not_called()


def test_due_today_is_not_overdue():
    unit=Unit()
    with pytest.raises(PaymentOverdueReminderConflict):
        PaymentOverdueReminderApplication(lambda:unit,lambda:datetime(2032,5,10,15,59,tzinfo=timezone.utc)).send(PAYMENT,'key',ActorContext('union'))
    unit.delivery_tasks.enqueue.assert_not_called()


def test_missing_recipient_retains_payment_without_task():
    unit=Unit();unit.payment_overdue_reminders.recipient.return_value=None
    with pytest.raises(PaymentOverdueReminderConflict,match='recipient_unavailable'):
        PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(PAYMENT,'key',ActorContext('union'))
    unit.delivery_tasks.enqueue.assert_not_called()


def test_send_commits_task_and_human_audit_without_provider():
    unit=Unit()
    assert PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(PAYMENT,'key',ActorContext('union'))==(1,'pending')
    task=unit.delivery_tasks.enqueue.call_args.args[0]
    assert task.source_aggregate_identity==PAYMENT.obligation_identity
    assert task.correlation_id.value==payment_reference(PAYMENT)+':0'
    assert '18,000' in task.payload_json and '第一期' not in task.payload_json
    body = json.loads(task.payload_json)['contents']['body']['contents']
    assert any(item.get('text') == f'到期日：{PAYMENT.due_date}' for item in body)
    unit.commit.assert_called_once();unit.audit.append.assert_called_once()


def test_replay_returns_original_work_even_after_finance_changed():
    unit=Unit()
    unit.payment_overdue_reminders.payment.return_value=None
    unit.payment_overdue_reminders.existing.return_value=SimpleNamespace(task_id=SimpleNamespace(value=8),status=SimpleNamespace(value='sent'),
        request=SimpleNamespace(source_aggregate_type='manual_payment_overdue_reminder',source_aggregate_identity=PAYMENT.obligation_identity,correlation_id=SimpleNamespace(value=payment_reference(PAYMENT)+':0')))
    assert PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(PAYMENT,'key',ActorContext('union'))==(8,'sent')
    unit.payment_overdue_reminders.has_pending.assert_not_called();unit.delivery_tasks.enqueue.assert_not_called()


def test_different_operation_cannot_queue_while_same_obligation_is_in_flight():
    unit=Unit()
    unit.payment_overdue_reminders.has_pending.return_value=True
    with pytest.raises(PaymentOverdueReminderConflict,match='payment_overdue_reminder_in_flight'):
        PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(PAYMENT,'new-operation',ActorContext('union'))
    unit.payment_overdue_reminders.payment.assert_called_once_with(PAYMENT.obligation_identity,lock=True)
    unit.payment_overdue_reminders.has_pending.assert_called_once_with(PAYMENT.obligation_identity,lock=True)
    unit.delivery_tasks.enqueue.assert_not_called();unit.audit.append.assert_not_called();unit.commit.assert_not_called()


@pytest.mark.parametrize('stage',['deposit','first','second'])
def test_configured_copy_survives_delivery_guard_but_stale_facts_still_cancel(stage):
    payment=replace(PAYMENT,payment_stage=stage)
    unit=Unit()
    unit.payment_overdue_reminders.payment.return_value=payment
    if stage!='deposit':
        unit.payment_overdue_reminders.recipient.return_value=ReminderRecipient(
            LineRecipient(LineRecipientType.GROUP,LineGroupId('C'+'1'*32)),1)
    template=dict(default_copy_templates()['payment-overdue-'+stage])
    content_map = json.loads(template['content'])
    for k in content_map:
        if k.endswith('/text') or k == 'altText':
            content_map[k] += ' 感謝您的協助。'
    template['content'] = json.dumps(content_map, ensure_ascii=False)
    unit.configurations=SimpleNamespace(get=lambda _:SimpleNamespace(
        revision=SimpleNamespace(value=1),definition_json=json.dumps({'templates':[template]})))
    PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(payment,'custom-copy',ActorContext('union'))
    request=unit.delivery_tasks.enqueue.call_args.args[0]
    assert '感謝您的協助。' in request.payload_json
    assert f'{payment.remaining_amount_ntd:,}' in request.payload_json
    body = json.loads(request.payload_json)['contents']['body']['contents']
    assert any(item.get('text') == f'到期日：{payment.due_date}' for item in body)
    repository=MySqlPaymentOverdueReminderRepository(None)
    repository.payments=SimpleNamespace(get=Mock(return_value=payment))
    repository.recipient=unit.payment_overdue_reminders.recipient
    unit.payment_overdue_reminders=repository
    unit.delivery_tasks.cancel=Mock()
    task=SimpleNamespace(task_id=SimpleNamespace(value=1),request=request)
    # Later configuration edits do not invalidate the already queued snapshot.
    unit.configurations.get=Mock(side_effect=AssertionError('delivery must not re-render queued copy'))
    assert payment_overdue_delivery_is_current(unit,task,NOW)
    unit.delivery_tasks.cancel.assert_not_called()
    repository.payments.get.return_value=replace(payment,remaining_amount_ntd=payment.remaining_amount_ntd-1)
    assert not payment_overdue_delivery_is_current(unit,task,NOW)
    unit.delivery_tasks.cancel.assert_called_once()


@pytest.mark.parametrize('change',[
    {'projection_version':4},{'obligation_event_id':8},{'due_date':date(2032,5,11)},
    {'payment_stage':'first'},{'remaining_amount_ntd':0},
])
def test_provider_guard_still_rejects_changed_payment_provenance(change):
    unit=Unit()
    PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(PAYMENT,'key',ActorContext('union'))
    repository=MySqlPaymentOverdueReminderRepository(None)
    repository.payments=SimpleNamespace(get=Mock(return_value=replace(PAYMENT,**change)))
    repository.recipient=unit.payment_overdue_reminders.recipient
    task=SimpleNamespace(request=unit.delivery_tasks.enqueue.call_args.args[0])
    assert not repository.delivery_is_current(task,NOW)


@pytest.mark.parametrize('recipient',[
    None,ReminderRecipient(LineRecipient(LineRecipientType.USER,LineUserId('U'+'2'*32)),0),
    ReminderRecipient(LineRecipient(LineRecipientType.USER,LineUserId('U'+'1'*32)),1),
])
def test_provider_guard_still_rejects_unavailable_or_changed_recipient(recipient):
    unit=Unit()
    PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send(PAYMENT,'key',ActorContext('union'))
    repository=MySqlPaymentOverdueReminderRepository(None)
    repository.payments=SimpleNamespace(get=Mock(return_value=PAYMENT))
    repository.recipient=Mock(return_value=recipient)
    task=SimpleNamespace(request=unit.delivery_tasks.enqueue.call_args.args[0])
    assert not repository.delivery_is_current(task,NOW)


@pytest.mark.parametrize('stage,label',[('deposit','訂金'),('first','第一期款'),('second','第二期款')])
def test_copy_has_only_selected_stage_remaining(stage,label):
    assert reminder_text(replace(PAYMENT,payment_stage=stage))==f'本案{label}尚有 NT$ 18,000 未確認入帳，請協助確認繳款，謝謝。'


def test_manual_case_notice_allows_future_due_but_uses_existing_queue_and_actor_audit():
    from subsystems.line.payment_overdue_reminders import CASE_SOURCE_TYPE
    future=replace(PAYMENT,due_date=date(2099,1,1))
    unit=Unit();unit.payment_overdue_reminders.payment.return_value=future
    from subsystems.client_finance.payment_reminder_query import ClientPaymentReminderFacts
    unit.payment_overdue_reminders.case_facts=Mock(return_value=(ClientPaymentReminderFacts(future,None,True,'訂單成立'),))
    result=PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send_case(future,'future-operation',ActorContext('union'))
    assert result==(1,'pending')
    request=unit.delivery_tasks.enqueue.call_args.args[0]
    assert request.source_aggregate_type==CASE_SOURCE_TYPE
    assert request.source_aggregate_identity==PAYMENT.obligation_identity
    unit.commit.assert_called_once()


def test_manual_case_notice_does_not_enqueue_paid_or_stale_periods():
    unit=Unit();unit.payment_overdue_reminders.payment.return_value=replace(PAYMENT,remaining_amount_ntd=0)
    with pytest.raises(PaymentOverdueReminderConflict):
        PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send_case(PAYMENT,'paid-operation',ActorContext('union'))
    unit.delivery_tasks.enqueue.assert_not_called()


def test_case_notice_exposes_last_success_time_and_current_work_without_enqueue():
    from subsystems.client_finance.payment_reminder_query import ClientPaymentReminderFacts
    from subsystems.line.payment_overdue_reminders import CaseReminderRecord
    unit=Unit();repo=unit.payment_overdue_reminders
    repo.case_facts=Mock(return_value=(ClientPaymentReminderFacts(PAYMENT,None,True,'訂單成立'),))
    repo.history=Mock(return_value=(
        CaseReminderRecord(9,NOW,NOW,'sent','completed body'),
        CaseReminderRecord(8,NOW,None,'failed','superseded failure'),
        CaseReminderRecord(7,NOW,None,'pending','queued'),
    ))
    rows=PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).case(PAYMENT.case_no)
    assert [row.payment_stage for row in rows]==['deposit','first','second']
    current=next(row for row in rows if row.payment_stage==PAYMENT.payment_stage)
    assert current.can_send and current.message
    assert current.last_sent_at == NOW
    assert [record.task_id for record in current.history] == [7]
    unit.delivery_tasks.enqueue.assert_not_called();unit.commit.assert_not_called()



def test_historical_old_debt_stays_manual_without_inventing_contract_completion():
    from subsystems.client_finance.payment_reminder_query import ClientPaymentReminderFacts
    from subsystems.orders.notification_continuation_query import OrderNotificationContinuationFacts
    unit=Unit()
    facts=ClientPaymentReminderFacts(PAYMENT,date(2032,5,10),False,'服務中',
        OrderNotificationContinuationFacts(True,True,date(2032,5,11)))
    unit.payment_overdue_reminders.case_facts=Mock(return_value=(facts,))
    unit.payment_overdue_reminders.history=Mock(return_value=())
    app=PaymentOverdueReminderApplication(lambda:unit,lambda:NOW)
    assert app.case(PAYMENT.case_no)[0].can_send
    assert app.send_case(PAYMENT,'human-selected-old-debt',ActorContext('union'))==(1,'pending')
    assert not facts.contract_completed
    assert not facts.notification_continuation.allows_automatic_payment(PAYMENT.due_date)
    unit.delivery_tasks.enqueue.assert_called_once()


def test_historical_without_formal_schedule_cannot_be_manually_queued_from_case():
    from subsystems.client_finance.payment_reminder_query import ClientPaymentReminderFacts
    from subsystems.orders.notification_continuation_query import OrderNotificationContinuationFacts
    unit=Unit()
    facts=ClientPaymentReminderFacts(PAYMENT,date(2032,5,10),False,'訂單成立',
        OrderNotificationContinuationFacts(True,False))
    unit.payment_overdue_reminders.case_facts=Mock(return_value=(facts,))
    with pytest.raises(PaymentOverdueReminderConflict,match='payment_case_source_changed'):
        PaymentOverdueReminderApplication(lambda:unit,lambda:NOW).send_case(PAYMENT,'not-arranged',ActorContext('union'))
    unit.delivery_tasks.enqueue.assert_not_called()


@pytest.mark.parametrize("path", [
    "/api/v1/line/order-change/apply",
    "/api/v1/line/payment-overdue-reminders/send",
    "/api/v1/line/payment-overdue-reminders/cases/send",
])
def test_retired_customer_change_and_desktop_reminders_keep_native_404(path):
    from fastapi.testclient import TestClient
    from api.main import app
    from api.nas_apps import line_app

    for application in (app, line_app()):
        # Do not enter app lifespan or attach to a database.
        response = TestClient(application).post(path, json={})
        assert response.status_code == 404
        assert application.openapi()["paths"].get(path, {}).get("post") is None
