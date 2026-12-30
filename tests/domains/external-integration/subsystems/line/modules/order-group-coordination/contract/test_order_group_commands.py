"""Current group commands: mobile whitespace, saved URL and fresh delivery gates."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
from typing import Literal

import pytest

from domains.line.delivery import LineDeliveryLease, LineDeliveryStatus
from domains.line.identities import LineDeliveryTaskId, LineGroupId, LineSourceType, LineUserId
from domains.line.order_group import LineOrderGroupBindingSnapshot, LineOrderGroupBindingStatus
from shared_kernel.identities import ExpectedVersion
from subsystems.line.delivery_worker import LineDeliveryWorker
from subsystems.line.delivery_contracts import REPLY_ONLY_WEBHOOK_SOURCE
from subsystems.line.order_group_application import LineOrderGroupApplication
from subsystems.line.order_group_contracts import (
    GroupBindingPreviousReply,
    GroupBindingReplyStage,
    LineOrderGroupAudienceNotReady,
    LineOrderGroupInvitationSettings,
    OrderLineAudience,
    group_binding_reply_key_prefix,
)

NOW = datetime(2026, 10, 22, tzinfo=timezone.utc)
URL = 'https://line.me/R/ti/g/example'
CASE = '115000157'


class Groups:
    def __init__(self):
        self.settings = None
        self.binds = []
        self.relays = []
        self.member_history = ['joined']
        self.membership_calls = []

    def get(self, case_no):
        return self.settings.binding if self.settings and self.settings.binding.case_no == case_no else None

    def get_by_group(self, group_id):
        binding = self.get(CASE)
        return binding if binding and binding.group_id.value == group_id else None

    def bind(self, command):
        self.binds.append(command)
        binding = LineOrderGroupBindingSnapshot(command.case_no, command.group_id,
                    LineOrderGroupBindingStatus.BOUND, ExpectedVersion(command.expected_version.value + 1))
        self.settings = LineOrderGroupInvitationSettings(binding, None)

    def get_invitation(self, case_no, *, lock=False):
        return self.settings

    def save_invitation_url(self, binding, url):
        self.settings = LineOrderGroupInvitationSettings(binding, url)

    def sync_participants(self, audience):
        pass

    def record_membership_event(self, **kwargs):
        self.membership_calls.append(kwargs)
        return False

    def record_invitation_relay(self, relay, key):
        self.relays.append(relay)


class Deliveries:
    def __init__(self):
        self.requests = {}
        self.cancelled = []
        self.current = None

    def enqueue(self, request):
        existing = self.requests.setdefault(request.idempotency_key.value, request)
        assert request == existing

    def get(self, task_id):
        return self.current

    def cancel(self, command):
        self.cancelled.append(command)


class Uow:
    def __init__(self):
        self.order_groups = Groups()
        self.delivery_tasks = Deliveries()
        self.events = {}
        self.webhook_inbox = NS(latest_group_binding_reply=self.latest_group_binding_reply)
        self.audience = OrderLineAudience(CASE, LineUserId('U-customer'), (LineUserId('U-staff'),))
        self.order_audiences = NS(get=lambda case: self.audience)
        self.admins = NS(get_linked_admin=lambda user: NS(admin_user_id=7, role='line_agent'))
        self.audits = []
        self.audit = NS(append=self.audits.append)
        self.commits = 0

    def __enter__(self): return self
    def __exit__(self, *args): return False
    def commit(self): self.commits += 1

    def latest_group_binding_reply(self, event):
        prefix = group_binding_reply_key_prefix(event)
        for key, request in reversed(self.delivery_tasks.requests.items()):
            if key.startswith(prefix):
                stage = GroupBindingReplyStage(key.rsplit(':', 1)[-1])
                return GroupBindingPreviousReply(stage, self.events[request.source_aggregate_identity])
        return None


def inbox(text, event_id='event-1'):
    return NS(event=NS(source=NS(source_type=LineSourceType.GROUP, source_id='C-group', user_id=LineUserId('U-admin')),
              destination_id=NS(value='U-destination'), event_id=NS(value=event_id), occurred_at=NOW,
              payload_json=json.dumps({'message': {'type': 'text', 'text': text}})))


def command(uow, text, event_id='event-1'):
    assert LineOrderGroupApplication(lambda: NOW).handle_message(inbox(text, event_id), uow)


def replies(uow):
    return [json.loads(r.payload_json)['text'] for r in uow.delivery_tasks.requests.values()
            if r.source_aggregate_type in {'line_webhook_event', REPLY_ONLY_WEBHOOK_SOURCE}]


def invitations(uow):
    return [r for r in uow.delivery_tasks.requests.values() if r.source_aggregate_type == 'line_order_group_invitation']


def guided_message(uow, text, seconds, *, group='C-group', sender='U-admin', inline=True, event_id=None):
    message = inbox(text, event_id or f'guided-{group}-{sender}-{seconds}')
    message.event.occurred_at = NOW + timedelta(seconds=seconds)
    message.event.source.source_id = group
    message.event.source.user_id = LineUserId(sender)
    uow.events[message.event.event_id.value] = message.event
    app = LineOrderGroupApplication(lambda: message.event.occurred_at)
    handle = app.handle_reply if inline else app.handle_message
    return handle(message, uow)


@pytest.mark.parametrize('start_command', ['綁定訂單', '綁定群組'])
def test_guided_binding_replies_at_each_step_then_queues_private_invitations_once(start_command: str) -> None:
    uow = Uow()
    assert guided_message(uow, start_command, 1)
    case_prompt = '請輸入案件編號。'
    assert replies(uow) == [case_prompt]
    assert uow.order_groups.settings is None and invitations(uow) == []
    assert guided_message(uow, CASE, 3, inline=False)
    url_prompt = '請輸入邀請連結。\n從右上角設定選擇「邀請」，再複製「邀請網址」。'
    assert replies(uow) == [case_prompt, url_prompt]
    assert uow.order_groups.settings is None and invitations(uow) == []

    assert guided_message(uow, URL, 5)
    assert uow.order_groups.settings.invitation_url == URL
    assert replies(uow) == [
        case_prompt,
        url_prompt,
        f'已設定案件 {CASE} 的服務群組。\n已將客戶及月嫂的群組邀請連結排入發送。',
    ]
    assert {request.recipient.identity.value for request in invitations(uow)} == {'U-customer', 'U-staff'}
    assert all(request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
               for request in uow.delivery_tasks.requests.values() if request.recipient.recipient_type.value == 'group')
    assert not guided_message(uow, URL, 5)
    assert not guided_message(uow, URL, 6)
    assert len(invitations(uow)) == 2


@pytest.mark.parametrize(
    ('affected_side', 'expected_reply'),
    [
        ('customer', '本案媽媽的 LINE 綁定未通過核對。請到後台「身分綁定」確認。'),
        ('staff', '本案沒有通過 LINE 綁定核對的指派月嫂。請到後台確認本案的月嫂指派及「身分綁定」。'),
        ('both', '本案媽媽的 LINE 綁定未通過核對，也沒有通過核對的指派月嫂。請到後台確認月嫂指派及雙方的「身分綁定」。'),
    ],
)
def test_guided_case_number_replies_with_the_side_that_failed_binding_verification(
    affected_side: Literal['customer', 'staff', 'both'], expected_reply: str,
) -> None:
    uow = Uow()

    def reject(_case_no: str) -> OrderLineAudience:
        raise LineOrderGroupAudienceNotReady(affected_side)

    uow.order_audiences.get = reject
    assert guided_message(uow, '綁定訂單', 1)
    assert guided_message(uow, CASE, 3)
    assert replies(uow) == ['請輸入案件編號。', expected_reply]
    assert all(request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE
               for request in uow.delivery_tasks.requests.values())
    assert uow.order_groups.settings is None and not uow.audits and not invitations(uow)

    uow.order_audiences.get = lambda _case_no: uow.audience
    assert guided_message(uow, CASE, 5)
    assert replies(uow)[-1].startswith('請輸入邀請連結。')


def test_guided_binding_ignores_other_sources_and_expired_messages_and_retries_invalid_url():
    uow = Uow()
    assert guided_message(uow, '綁定訂單', 1)
    assert not guided_message(uow, CASE, 2, sender='U-other')
    assert not guided_message(uow, CASE, 2, group='C-other')
    assert guided_message(uow, CASE, 3)
    assert not guided_message(uow, URL, 2)
    for seconds, bad_url in enumerate(('https://example.com/invite', 'line.me/R/ti/g/example'), start=4):
        assert guided_message(uow, bad_url, seconds)
        assert '邀請連結格式不正確' in replies(uow)[-1]
    assert not guided_message(uow, URL, 604)
    assert uow.order_groups.settings is None and invitations(uow) == []


def test_guided_binding_rechecks_permission_and_payment_before_writing():
    uow = Uow()
    assert guided_message(uow, '綁定訂單', 1)
    assert guided_message(uow, CASE, 3)
    uow.admins.get_linked_admin = lambda user: None
    assert guided_message(uow, URL, 4)
    assert '工會人員' in replies(uow)[-1]
    uow.admins.get_linked_admin = lambda user: NS(admin_user_id=7, role='line_agent')

    def unpaid(case_no):
        raise RuntimeError('settled_deposit_required_for_line_group')

    uow.order_audiences.get = unpaid
    assert guided_message(uow, URL, 5)
    assert '訂金尚未確認入帳' in replies(uow)[-1]
    assert uow.order_groups.settings is None and invitations(uow) == []


def test_guided_second_invitation_failure_propagates_to_outer_transaction():
    uow = Uow()
    assert guided_message(uow, '綁定訂單', 1)
    assert guided_message(uow, CASE, 3)
    enqueue = uow.delivery_tasks.enqueue

    def fail_second_invitation(request):
        if request.recipient.identity.value == 'U-staff':
            raise KeyError('invitation enqueue failed')
        enqueue(request)

    uow.delivery_tasks.enqueue = fail_second_invitation
    with pytest.raises(KeyError, match='invitation enqueue failed'):
        guided_message(uow, URL, 5)
    assert len(replies(uow)) == 2
    assert uow.commits == 0


@pytest.mark.parametrize('separator', [' ', '   ', '\u3000', '\n', '\r\n', '\t\n\u3000'])
def test_setup_accepts_mobile_whitespace_and_saves_without_private_invitations(separator):
    uow = Uow()
    command(uow, separator.join(('綁定訂單', CASE, URL)))
    assert uow.order_groups.settings.invitation_url == URL
    assert replies(uow) == [f'已設定案件 {CASE} 的服務群組。']
    assert not invitations(uow) and not uow.order_groups.relays and not uow.commits
    assert URL not in repr(uow.order_groups.settings) and URL not in repr(uow.audits)


@pytest.mark.parametrize(('text','hint'), [
    (f'綁定訂單 {CASE}', '請貼上本群組邀請網址'),
    (f'綁定訂單 {URL}', '請填寫案件編號'),
    (f'綁定訂單{CASE} {URL}', '加空白或換行'),
    (f'綁定訂單 {CASE}{URL}', '加空白或換行'),
    (f'綁定訂單 {CASE} https://line.me/R/ti/g/\nexample', '網址中間不要換行'),
    (f'綁定訂單 {CASE} {URL} 額外說明', '只填寫'),
    (f'綁定訂單 {CASE} https://example.com/invite', '邀請網址格式不正確'),
    (f'綁定訂單 {CASE} https://line.me:443/R/ti/g/example', '邀請網址格式不正確'),
    (f'綁定訂單 {CASE} https://fake@line.me/R/ti/g/example', '邀請網址格式不正確'),
    (f'綁定訂單 {CASE} {URL}?extra=1', '邀請網址格式不正確'),
    (f'發送邀請連結 {URL}', '只需輸入「發送邀請」'),
    (f'發送邀請 {URL}', '只需輸入「發送邀請」'),
])
def test_malformed_and_retired_commands_explain_current_format_without_mutating(text, hint):
    uow = Uow()
    command(uow, text)
    assert hint in replies(uow)[0] and '格式：綁定訂單 案件編號 邀請網址' in replies(uow)[0]
    assert not uow.order_groups.binds and not uow.order_groups.relays and not invitations(uow)


def test_url_update_keeps_binding_version_and_membership_then_bare_invite_uses_saved_url():
    uow = Uow()
    command(uow, f'綁定訂單 {CASE} {URL}')
    version = uow.order_groups.settings.binding.version
    command(uow, f'綁定訂單\n{CASE}\n{URL}2', 'event-2')
    assert len(uow.order_groups.binds) == 1
    assert uow.order_groups.settings.binding.version == version
    assert uow.order_groups.member_history == ['joined']
    command(uow, '\n 發送邀請\n', 'event-3')
    command(uow, '發送邀請', 'event-3')  # durable enqueue identity and time stay replay-stable
    assert len(invitations(uow)) == 2
    assert {r.recipient.identity.value for r in invitations(uow)} == {'U-customer', 'U-staff'}
    assert all(json.loads(r.payload_json)['contents']['footer']['contents'][0]['action']['uri'] == URL+'2'
               for r in invitations(uow))


def test_unconfigured_or_legacy_binding_cannot_send():
    uow = Uow()
    command(uow, '發送邀請')
    assert '尚未設定' in replies(uow)[0]
    uow.order_groups.bind(NS(case_no=CASE, group_id=LineGroupId('C-group'), expected_version=ExpectedVersion(0)))
    command(uow, '發送邀請', 'event-2')
    assert '請先設定本群組邀請網址' in replies(uow)[1]
    assert not invitations(uow)


@pytest.mark.parametrize('text',[f'綁定訂單 {CASE} {URL}', '發送邀請'])
@pytest.mark.parametrize('gate',['unauthorized','unpaid','unbound'])
def test_setup_and_invite_keep_staff_payment_and_current_identity_gates(text, gate):
    uow = Uow()
    if gate == 'unauthorized':
        uow.admins.get_linked_admin = lambda _: None
    else:
        def reject(_case_no: str) -> OrderLineAudience:
            if gate == 'unpaid':
                raise RuntimeError('settled_deposit_required_for_line_group')
            raise LineOrderGroupAudienceNotReady('customer')

        uow.order_audiences.get = reject
    if text == '發送邀請':
        uow.order_groups.bind(NS(case_no=CASE, group_id=LineGroupId('C-group'), expected_version=ExpectedVersion(0)))
    command(uow, text)
    assert any(word in replies(uow)[0] for word in ('工會人員','尚未確認入帳','媽媽的 LINE 綁定未通過核對'))
    assert not invitations(uow) and not uow.order_groups.relays


def test_unexpected_save_failure_reaches_outer_rollback_and_never_acknowledges_success():
    uow = Uow()
    def failure(*_): raise RuntimeError('database_write_failure')
    uow.order_groups.save_invitation_url = failure
    with pytest.raises(RuntimeError, match='database_write_failure'):
        command(uow, f'綁定訂單 {CASE} {URL}')
    assert not replies(uow) and not invitations(uow)


@pytest.mark.parametrize('change', ['none','url','group','recipient','unpaid','cancelled','identity','legacy'])
def test_worker_rechecks_saved_configuration_and_eligibility_before_provider(change):
    uow = Uow()
    command(uow, f'綁定訂單 {CASE} {URL}')
    command(uow, '發送邀請', 'event-2')
    request = invitations(uow)[0]
    settings = uow.order_groups.settings
    if change == 'url': uow.order_groups.settings = replace(settings, invitation_url=URL+'2')
    if change == 'group': uow.order_groups.settings = replace(settings, binding=replace(settings.binding, group_id=LineGroupId('C-new'), version=ExpectedVersion(2)))
    if change == 'recipient': uow.audience = replace(uow.audience, customer_line_user_id=LineUserId('U-new'))
    if change in ('unpaid','cancelled'):
        def reject(_): raise RuntimeError('settled_deposit_required_for_line_group' if change == 'unpaid' else 'cancelled_order_cannot_bind_line_group')
        uow.order_audiences.get = reject
    if change == 'identity':
        def reject_identity(_case_no: str) -> OrderLineAudience:
            raise LineOrderGroupAudienceNotReady('staff')

        uow.order_audiences.get = reject_identity
    if change == 'legacy': request = replace(request, source_aggregate_identity=CASE+':legacy')
    lease = LineDeliveryLease(LineDeliveryTaskId(1), 'test', NOW, NOW+timedelta(seconds=60))
    task = NS(task_id=LineDeliveryTaskId(1), request=request, lease=lease)
    uow.delivery_tasks.current = NS(status=LineDeliveryStatus.PROCESSING, lease=lease)
    worker = LineDeliveryWorker(lambda: uow, None, 'test', lambda: NOW)
    assert worker._still_sendable(task) == (change == 'none')
    assert len(uow.delivery_tasks.cancelled) == (change != 'none')


def test_retired_alert_registration_command_has_no_effect_on_service_groups():
    uow = Uow()
    def forbidden(*args):
        pytest.fail("retired group command cannot register a target")
    application = LineOrderGroupApplication(lambda: NOW, alert_group_registrar=forbidden)
    assert application.handle_message(inbox("設定異常通知群組"), uow)
    assert not uow.delivery_tasks.requests and not uow.order_groups.binds
    assert not uow.audits and not uow.commits


def test_group_success_and_format_copy_are_configurable_and_reply_only(monkeypatch):
    from subsystems.line import order_group_application
    from subsystems.line.message_copy_catalog import default_copy_templates

    monkeypatch.setattr(
        order_group_application, "_group_command_aliases",
        lambda: (("綁定訂單", "群組開案"), ("送出邀請",)),
    )
    uow = Uow()
    defaults = default_copy_templates()
    one_line_errors = (
        ("群組開案", "empty"),
        (f"群組開案 {URL}", "case"),
        (f"群組開案 {CASE}", "url"),
        (f"群組開案{CASE} {URL}", "spacing"),
        (f"群組開案 {CASE}{URL}", "case-url-spacing"),
        (f"群組開案 {CASE} {URL} extra", "split"),
        (f"群組開案 ??? {URL}", "invalid-case"),
        (f"群組開案 {CASE} https://example.invalid/group", "invalid-url"),
    )
    content_by_key = {
        **{f"group-format-{key}": "{command} " + key for _, key in one_line_errors},
        "group-format-invite": "{invite_command}；{binding_format}",
        "group-format-guided-case": "請輸入正確案號。",
        "group-format-guided-url": "請貼上正確邀請連結。",
        "group-bound": "單行完成 {case_no}",
        "group-guided-bound": "三步完成 {case_no}",
        "group-invitations-queued": "已排入 {case_no} 共 {recipient_count} 人",
    }
    saved = [
        {**defaults[key], "content": content}
        for key, content in content_by_key.items()
    ]
    uow.configurations = NS(get=lambda _: NS(
        revision=NS(value=1), definition_json=json.dumps({"templates": saved}),
    ))

    for text, key in one_line_errors:
        command(uow, text, f"bad-{key}")
        assert replies(uow)[-1] == f"群組開案 {key}"
    command(uow, f"送出邀請 {URL}", "bad-invite")
    assert replies(uow)[-1] == "送出邀請；格式：綁定訂單 案件編號 邀請網址"
    assert not uow.order_groups.binds and not invitations(uow)

    assert guided_message(uow, "綁定訂單", 1)
    assert guided_message(uow, URL, 2)
    assert replies(uow)[-1] == "請輸入正確案號。"
    assert guided_message(uow, CASE, 3)
    assert guided_message(uow, "https://example.invalid/group", 4)
    assert replies(uow)[-1] == "請貼上正確邀請連結。"
    assert guided_message(uow, URL, 5)
    assert replies(uow)[-1] == f"三步完成 {CASE}"
    assert len(invitations(uow)) == 2

    command(uow, f"綁定訂單 {CASE} {URL}", "setup")
    assert replies(uow)[-1] == f"單行完成 {CASE}"
    command(uow, "送出邀請", "send")
    assert replies(uow)[-1] == f"已排入 {CASE} 共 2 人"

    uow.admins.get_linked_admin = lambda _: None
    command(uow, "送出邀請", "permission")
    assert replies(uow)[-1] == "此操作只允許已綁定 LINE 的工會人員使用。"
    feedback = [request for request in uow.delivery_tasks.requests.values()
                if request.recipient.identity.value == 'C-group']
    assert all(request.source_aggregate_type == REPLY_ONLY_WEBHOOK_SOURCE for request in feedback)
    assert all(URL not in request.payload_json for request in feedback)
    assert len(invitations(uow)) == 4
    assert {request.recipient.identity.value for request in invitations(uow)} == {'U-customer','U-staff'}
    assert all(request.source_aggregate_type == 'line_order_group_invitation' for request in invitations(uow))


def test_oversize_group_reply_expansion_uses_sendable_default(monkeypatch):
    from subsystems.line import order_group_application
    from subsystems.line.message_copy_catalog import default_copy_templates

    key = 'group-format-url'
    saved = {**default_copy_templates()[key], 'content': 'A' * 4990 + '{command}'}
    uow = Uow()
    uow.configurations = NS(get=lambda _: NS(
        revision=NS(value=1), definition_json=json.dumps({'templates': [saved]}),
    ))
    alias = '新指令' * 10
    monkeypatch.setattr(order_group_application, '_group_command_aliases', lambda: ((alias,), ('發送邀請',)))
    command(uow, f'{alias} {CASE}', 'bad-url')
    assert replies(uow)[-1] == order_group_application.GROUP_OPERATOR_REPLY_COPY[key].format(command=alias)

    alias = '新指令' * 1000
    command(uow, f'{alias} {CASE}', 'long-alias')
    assert replies(uow)[-1] == order_group_application.GROUP_OPERATOR_REPLY_COPY[key].format(command='綁定訂單')
    assert not uow.order_groups.binds and not invitations(uow)


def test_binding_checks_already_present_members_and_ordinary_message_is_not_consumed():
    uow = Uow()
    checked = []
    def presence(group, users):
        checked.append((group, users))
        return {"U-customer":"unknown", "U-staff":"present"}
    app = LineOrderGroupApplication(lambda: NOW, member_presence_checker=presence)
    assert app.handle_message(inbox(f"綁定訂單 {CASE} {URL}"), uow)
    assert checked == [("C-group", ("U-customer", "U-staff"))]
    synced = [call for call in uow.order_groups.membership_calls if call.get("expected_version") is not None]
    assert len(synced) == 1 and synced[0]["line_user_id"] == LineUserId("U-staff")
    assert synced[0]["event_type"] == "member_joined"
    message = inbox("一般發言", "ordinary-event")
    message.event.source.user_id = LineUserId("U-customer")
    assert not app.handle_message(message, uow)
    assert uow.order_groups.membership_calls[-1]["known_only"] is True
    assert uow.order_groups.membership_calls[-1]["only_if_changed"] is True


def test_binding_provider_timeout_does_not_break_existing_command():
    uow = Uow()
    def presence(*_):
        raise TimeoutError("synthetic transport")
    app = LineOrderGroupApplication(lambda: NOW, member_presence_checker=presence)
    assert app.handle_message(inbox(f"綁定訂單 {CASE} {URL}"), uow)
    assert uow.order_groups.get(CASE) is not None
    assert not any(call.get("expected_version") is not None for call in uow.order_groups.membership_calls)
