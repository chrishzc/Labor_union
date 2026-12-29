"""Execute the observation SQL and HTTP contracts without a database or provider effect."""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies.admin_auth import require_line_order_group_binder, require_line_order_group_reader
from api.routes import line_order_groups
from domains.line.delivery import LineDeliveryRequest, LineDeliveryStatus, LineDeliveryTaskSnapshot, LineMessageKind, LineRecipient, LineRecipientType
from domains.line.identities import LineDeliveryTaskId, LineGroupId, LineUserId
from domains.line.order_group import LineGroupInvitationRelay, LineOrderGroupBindingConflict, LineOrderGroupBindingNotFound, LineOrderGroupBindingSnapshot, LineOrderGroupBindingStatus
from infrastructure.mysql.line_media_order_group_repository import MySqlLineOrderGroupBindingRepository
from infrastructure.mysql.line_order_group_adapters import MySqlOrdersLineAudienceAdapter
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.line.capabilities import LineCapabilityDeniedError
from subsystems.line.order_group_application import LineOrderGroupAdminApplication, LineOrderGroupQueryApplication
from subsystems.line.order_group_contracts import DeleteLineOrderGroupHistoryCommand, LineOrderGroupAudienceNotReady, OrderLineAudience, UnbindLineOrderGroupCommand


@pytest.mark.parametrize("blocked", [None, "stale", "newer", "timeout"])
def test_group_invitation_resend_queues_only_the_exact_recipient_once(blocked):
    case_no = "CASE-1"
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    original_id, successor_id = LineDeliveryTaskId(21), LineDeliveryTaskId(22)
    customer, caregiver = LineUserId("Ucustomer"), LineUserId("Ustaff")
    audience = OrderLineAudience(case_no, customer, (caregiver,))
    group = LineGroupId("Ccase")
    version = ExpectedVersion(2)
    invitation_url = "https://line.me/R/ti/g/example"
    actor = ActorContext("admin:7", ("line.order_group.bind",))
    correlation = CorrelationId("fixture-group")
    scope = LineGroupInvitationRelay(case_no, group, invitation_url, (customer, caregiver), actor, correlation)
    request = LineDeliveryRequest(
        LineRecipient(LineRecipientType.USER, caregiver), LineMessageKind.TEXT,
        '{"text":"test","type":"text"}', now, IdempotencyKey("fixture-group-invite"),
        correlation, "line_order_group_invitation", f"{case_no}:{version.value}:{scope.invitation_fingerprint.value}",
    )
    original = LineDeliveryTaskSnapshot(original_id, request, LineDeliveryStatus.FAILED, 1)
    tasks = {original_id: original}
    enqueued = []
    receipts = {}
    commits = []

    def enqueue(candidate):
        enqueued.append(candidate)
        tasks[successor_id] = LineDeliveryTaskSnapshot(successor_id, candidate, LineDeliveryStatus.PENDING, 0)
        return tasks[successor_id]

    def cancel(command):
        tasks[command.task_id] = replace(tasks[command.task_id], status=LineDeliveryStatus.CANCELLED)

    def append(receipt, *, result_snapshot):
        assert result_snapshot == {"original_task_id": original_id.value, "task_id": successor_id.value}
        receipts[receipt.key] = receipt

    @contextmanager
    def unit():
        yield SimpleNamespace(
            delivery_tasks=SimpleNamespace(
                get=lambda task_id, **_: tasks.get(task_id),
                get_admin=lambda _: SimpleNamespace(error_code="line_http_400"),
                latest_group_invitation=lambda identity, recipient: successor_id if blocked == "newer" else original_id,
                attempts=lambda _: [SimpleNamespace(
                    provider_message_id=None, provider_outcome_type="timeout" if blocked == "timeout" else "rejected",
                )],
                enqueue=enqueue, cancel=cancel,
            ),
            order_audiences=SimpleNamespace(get=lambda _: audience),
            order_groups=SimpleNamespace(get_invitation=lambda _, **__: SimpleNamespace(
                binding=LineOrderGroupBindingSnapshot(
                    case_no, group, LineOrderGroupBindingStatus.BOUND,
                    ExpectedVersion(3) if blocked == "stale" else version,
                ),
                invitation_url=invitation_url,
            )),
            receipts=SimpleNamespace(get=receipts.get, append=append),
            audit=SimpleNamespace(append=lambda _: None),
            commit=lambda: commits.append(True),
        )

    application = LineOrderGroupAdminApplication(unit, lambda: now)
    if blocked is not None:
        with pytest.raises(LineOrderGroupBindingConflict, match="group_invitation_resend_not_current"):
            application.resend_invitation(case_no, original_id, actor)
        assert tasks[original_id].status is LineDeliveryStatus.FAILED
        assert enqueued == [] and commits == []
        return

    expected = (successor_id, LineDeliveryStatus.PENDING)
    assert application.resend_invitation(case_no, original_id, actor) == expected
    assert application.resend_invitation(case_no, original_id, actor) == expected
    assert len(enqueued) == 1
    assert enqueued[0].recipient == request.recipient
    assert enqueued[0].message_kind is LineMessageKind.FLEX
    assert invitation_url in enqueued[0].payload_json
    assert '月嫂' in enqueued[0].payload_json
    assert tasks[original_id].status is LineDeliveryStatus.CANCELLED
    assert commits == [True]


def prepare_paid_group_todos(connection):
    for case, order_status, state, amount, group in (
        ('PAID-1','訂單成立','settled',12000,None),
        ('PAID-2','洽談中','settled',18000,None),
        ('UNPAID','洽談中','unsettled',12000,None),
        ('ZERO','洽談中','settled',0,None),
        ('BOUND','訂單成立','settled',12000,'C-bound'),
        ('CANCELLED','訂單取消','settled',12000,None),
        ('COMPLETED','訂單完成','settled',12000,None),
    ):
        connection.db.execute('INSERT INTO orders(case_no,status) VALUES (?,?)',(case,order_status))
        connection.db.execute(
            'INSERT INTO client_deposit_settlement_projection (case_no, settlement_state, contracted_amount_ntd) VALUES (?,?,?)',
            (case, state, amount),
        )
        if group:
            connection.db.execute("INSERT INTO line_order_group_bindings VALUES (?,?,'active',1,'2026-10-22',NULL)",(case,group))
    connection.db.execute("INSERT INTO orders(case_no,status) VALUES ('NO-SETTLEMENT','訂單成立')")
    connection.db.execute("INSERT INTO line_order_group_bindings VALUES ('PAID-2',NULL,'unbound',0,'2026-10-22',NULL)")


def test_paid_uncreated_todos_only_include_unfinished_paid_cases_without_a_group(store):
    connection, repository=store
    prepare_paid_group_todos(connection)
    first=repository.paid_uncreated_todos(page=1,page_size=1)
    second=repository.paid_uncreated_todos(page=2,page_size=1)
    assert first.total==2 and first.total_pages==2
    assert [(item.case_no,item.deposit_amount_ntd) for item in first.items]==[('PAID-1',12000)]
    assert [item.case_no for item in second.items]==['PAID-2']
    assert repository.paid_uncreated_todos(page=3,page_size=1).items==()
    assert all(sql.lstrip().startswith('SELECT') for sql,_ in connection.executed)


def test_binding_or_deposit_reversal_removes_group_todo_on_readback(store):
    connection, repository=store
    prepare_paid_group_todos(connection)
    connection.db.execute("INSERT INTO line_order_group_bindings VALUES ('PAID-1','C-new','bound',1,'2026-10-22',NULL)")
    connection.db.execute("UPDATE client_deposit_settlement_projection SET settlement_state='unsettled' WHERE case_no='PAID-2'")
    page=repository.paid_uncreated_todos(page=1,page_size=25)
    assert page.total==0 and not page.items


def test_paid_group_todo_query_requires_capability_and_never_commits(store):
    connection, repository=store
    prepare_paid_group_todos(connection)
    application=make_application(repository)
    with pytest.raises(LineCapabilityDeniedError):
        application.paid_uncreated_todos(ActorContext('customer'),page=1,page_size=25)
    assert connection.executed==[]
    page=application.paid_uncreated_todos(ActorContext('admin:7',('line.order_group.read',)),page=1,page_size=25)
    assert page.total==2


def test_mobile_opening_greeting_skips_are_read_only_and_independent_of_paid_todos(monkeypatch, store):
    from api.routes import line_mobile_admin
    from fastapi import HTTPException

    connection, repository = store
    prepare_paid_group_todos(connection)
    connection.db.execute('''CREATE TABLE line_domain_audit_events (
        id INT PRIMARY KEY, action TEXT, aggregate_type TEXT, aggregate_identity TEXT, occurred_at_utc TEXT
    )''')
    connection.db.executemany('INSERT INTO line_domain_audit_events VALUES (?,?,?,?,?)', [
        (1, 'service_start_greeting_no_group', 'order_service_start_greeting', 'PAID-1', '2026-11-15 01:00:00'),
        (2, 'service_start_greeting_no_group', 'order_service_start_greeting', 'ZERO', '2026-11-15 01:00:00'),
        (3, 'service_start_greeting_queued', 'order_service_start_greeting', 'HIDDEN-1', '2026-11-15 01:00:00'),
        (4, 'service_start_greeting_no_group', 'unrelated', 'HIDDEN-2', '2026-11-15 01:00:00'),
    ])
    application = make_application(repository)
    monkeypatch.setattr(line_mobile_admin, 'LineOrderGroupQueryApplication', lambda _: application)

    def context(token, capability):
        assert capability.value == 'line.order_group.read'
        if token != 'staff':
            raise HTTPException(403, 'staff binding required')
        return None, ActorContext('admin:7', ('line.order_group.read',))

    monkeypatch.setattr(line_mobile_admin, '_mobile_admin_context', context)
    request = line_mobile_admin._PaidOrderGroupTodoRequest
    with pytest.raises(HTTPException, match='staff binding required'):
        line_mobile_admin.paid_order_group_todos(request(line_id_token='customer', view='opening_greeting_skips'))
    assert connection.executed == []
    page_one = line_mobile_admin.paid_order_group_todos(request(line_id_token='staff', view='opening_greeting_skips', page_size=1)).data
    page_two = line_mobile_admin.paid_order_group_todos(request(line_id_token='staff', view='opening_greeting_skips', page=2, page_size=1)).data
    assert page_one.total == 2 and page_one.total_pages == 2
    assert page_one.model_dump(mode='json')['items'] == [{'case_no': 'ZERO', 'occurred_at': '2026-11-15T01:00:00Z'}]
    assert [item.case_no for item in page_two.items] == ['PAID-1']
    paid = line_mobile_admin.paid_order_group_todos(request(line_id_token='staff')).data
    assert [item.case_no for item in paid.items] == ['PAID-1', 'PAID-2']


def test_mobile_paid_group_todo_is_verified_paginated_and_read_only(monkeypatch,store):
    from api.routes import line_mobile_admin
    from fastapi import HTTPException
    from types import SimpleNamespace
    connection,repository=store
    prepare_paid_group_todos(connection)
    capabilities=[]
    @contextmanager
    def unit():
        yield SimpleNamespace(order_groups=repository)
    def context(token,capability):
        capabilities.append(capability.value)
        if token!='staff': raise HTTPException(403,'staff binding required')
        return None,ActorContext('admin:7',('line.order_group.read',))
    monkeypatch.setattr(line_mobile_admin,'open_line_unit_of_work',unit)
    monkeypatch.setattr(line_mobile_admin,'_mobile_admin_context',context)
    api=FastAPI();api.include_router(line_mobile_admin.router)
    client=TestClient(api)
    path='/api/v1/line/mobile-admin/order-group-todos'
    response=client.post(path,json={'line_id_token':'staff','page':1,'page_size':1})
    assert response.status_code==200
    page=response.json()['data']
    assert page['total']==2 and page['items']==[{'case_no':'PAID-1','deposit_amount_ntd':12000}]
    assert capabilities==['line.order_group.read']
    connection.executed.clear()
    assert client.post(path,json={'line_id_token':'customer'}).status_code==403
    assert client.post(path,json={'line_id_token':'staff','page':0}).status_code==422
    assert not connection.executed


class Connection:
    """SQLite executes the workspace SQL with MySQL-specific syntax translated."""
    def __init__(self, *, writes=False):
        self.writes = writes
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function('CONCAT', -1, lambda *values: ''.join(str(value) for value in values))
        self.db.create_function('IF', 3, lambda condition, yes, no: yes if condition else no)
        self.db.create_function('UTC_TIMESTAMP', 1, lambda precision: '2026-10-15 04:00:00')
        self.executed = []
        self.db.executescript('''
          CREATE TABLE orders (case_no TEXT PRIMARY KEY, client_id INT, staff_id INT, status TEXT DEFAULT '訂單成立');
          CREATE TABLE clients (id INT PRIMARY KEY, name TEXT, line_user_id TEXT);
          CREATE TABLE staff (id INT PRIMARY KEY, name TEXT, line_user_id TEXT, union_no TEXT);
          CREATE TABLE case_staff_assignments (case_no TEXT, staff_id INT, status TEXT, generation_id INT);
          CREATE TABLE scheduling_aggregates (case_no TEXT PRIMARY KEY, effective_generation_id INT);
          CREATE TABLE caregiver_matching_plans (id INT PRIMARY KEY, case_no TEXT, is_active INT, status TEXT);
          CREATE TABLE caregiver_matching_plan_segments (id INT PRIMARY KEY, plan_id INT, staff_id INT);
          CREATE TABLE matching_response_events (id INT PRIMARY KEY, plan_id INT, segment_id INT, response_type TEXT, response_value TEXT, occurred_at_utc TEXT);
          CREATE TABLE client_deposit_settlement_projection (case_no TEXT PRIMARY KEY, settlement_state TEXT, contracted_amount_ntd INT, settlement_identity TEXT);
          CREATE TABLE line_identity_role_bindings (subject_type TEXT, subject_reference TEXT, binding_status TEXT, line_user_id TEXT);
          CREATE TABLE line_order_group_bindings (case_no TEXT PRIMARY KEY, group_id TEXT, binding_status TEXT, aggregate_version INT, updated_at_utc TEXT, last_invitation_at_utc TEXT);
          CREATE TABLE line_order_group_binding_events (id INTEGER PRIMARY KEY, case_no TEXT, action TEXT, resulting_group_id TEXT, resulting_version INT, occurred_at_utc TEXT DEFAULT CURRENT_TIMESTAMP);
          CREATE TABLE line_order_group_runtime_events (id INTEGER PRIMARY KEY, case_no TEXT, event_type TEXT, line_user_id TEXT, occurred_at_utc TEXT DEFAULT CURRENT_TIMESTAMP, invitation_fingerprint TEXT, actor_id TEXT, idempotency_key TEXT UNIQUE, correlation_id TEXT);
          CREATE TABLE line_order_group_participants (case_no TEXT, participant_type TEXT, line_user_id TEXT, invitation_status TEXT, joined_at_utc TEXT, left_at_utc TEXT, UNIQUE(case_no,participant_type,line_user_id));
        ''')

    @contextmanager
    def cursor(self):
        cursor = self.db.cursor()
        connection = self
        class Cursor:
            def execute(self, sql, args=()):
                assert connection.writes or sql.lstrip().startswith(('SELECT', 'WITH')), 'workspace attempted a mutation'
                connection.executed.append((sql, tuple(args)))
                if connection.writes and sql.startswith('SET @line_group_history_delete_'):
                    return  # MySQL session state and immutable triggers are exercised by the schema tests.
                sql = sql.removesuffix(' FOR UPDATE').replace('%s', '?')
                sql = re.sub(r'CAST\((\w+\.id) AS CHAR CHARACTER SET utf8mb4\)\s*COLLATE utf8mb4_unicode_ci', r'CAST(\1 AS TEXT)', sql)
                if connection.writes:
                    sql = sql.replace('INSERT IGNORE', 'INSERT OR IGNORE')
                    if 'ON DUPLICATE KEY UPDATE' in sql:
                        sql = sql.split('ON DUPLICATE KEY UPDATE')[0] + 'ON CONFLICT DO NOTHING'
                        args = args[:-1]
                cursor.execute(sql, args)

            @property
            def rowcount(self): return cursor.rowcount

            def row(self, raw):
                if raw is None: return None
                return {key: datetime.fromisoformat(raw[key]) if key.endswith('_utc') and raw[key] is not None else raw[key] for key in raw.keys()}

            def fetchone(self): return self.row(cursor.fetchone())
            def fetchall(self): return [self.row(row) for row in cursor.fetchall()]
        try:
            yield Cursor()
        finally:
            cursor.close()


def seed(connection, index=1, *, status='bound'):
    case = f'CASE-{index:03d}'
    db = connection.db
    db.execute('INSERT INTO clients VALUES (?,?,?)', (index, f'客戶{index}', f'U-c{index}'))
    db.execute('INSERT INTO staff (id,name,line_user_id) VALUES (?,?,?)', (index, f'月嫂{index}', f'U-s{index}'))
    db.execute('UPDATE staff SET union_no=? WHERE id=?', (f'A{index:03d}', index))
    db.execute('INSERT INTO orders(case_no,client_id,staff_id) VALUES (?,?,?)', (case,index,index))
    db.executemany('INSERT INTO line_identity_role_bindings VALUES (?,?,?,?)', [('customer',str(index),'bound',f'U-c{index}'),('staff',str(index),'bound',f'U-s{index}')])
    db.execute('INSERT INTO line_order_group_bindings VALUES (?,?,?,?,?,?)', (case,f'C-group-{index}',status,1,'2026-10-15 01:00:00',None))
    db.execute('INSERT INTO line_order_group_binding_events VALUES (?,?,?,?,?,?)', (index,case,'bound',f'C-group-{index}',1,'2026-10-15 01:00:00'))
    return case


def event(connection, index, case, kind, identity, occurred='2026-10-15 02:00:00'):
    connection.db.execute('INSERT INTO line_order_group_runtime_events (id,case_no,event_type,line_user_id,occurred_at_utc) VALUES (?,?,?,?,?)', (index,case,kind,identity,occurred))


@pytest.fixture
def store():
    connection = Connection()
    try: yield connection, MySqlLineOrderGroupBindingRepository(connection)
    finally: connection.db.close()


def test_server_paging_search_and_attention_priority(store):
    connection, repository = store
    for index in range(1,42): seed(connection,index,status='attention' if index==41 else 'bound')
    event(connection, 1, 'CASE-041', 'member_left', 'U-s41')
    first=repository.workspace_list(search=None,status=None,page=1,page_size=25)
    second=repository.workspace_list(search=None,status=None,page=2,page_size=25)
    assert (first.total,first.total_pages,len(first.items),len(second.items))==(41,2,25,16)
    assert first.items[0].case_no=='CASE-041'
    assert next(member for member in first.items[0].members if member.role == 'staff').staff_union_no == 'A041'
    assert {item.case_no for item in first.items}.isdisjoint(item.case_no for item in second.items)
    filtered=repository.workspace_list(search='041',status='attention',page=1,page_size=25)
    assert filtered.total==1 and filtered.items[0].customer_name=='客戶41'
    assert repository.workspace_list(search='CASE_%',status=None,page=1,page_size=25).total==0
    assert any('LIMIT %s OFFSET %s' in sql for sql,_ in connection.executed)


def test_current_canonical_audience_and_membership_are_read_without_mutation(store):
    connection,repository=store;case=seed(connection)
    event(connection,1,case,'member_joined','U-c1')
    event(connection,2,case,'member_joined','U-s1')
    event(connection,3,case,'member_left','U-s1','2026-10-15 03:00:00')
    record=repository.workspace_get(case)
    assert [(member.role,member.name,member.membership_status) for member in record.members]==[('customer','客戶1','joined'),('staff','月嫂1','left')]
    assert record.latest_event.event_type=='member_left' and record.latest_event.participant_name=='月嫂1'
    assert record.latest_event.participant_union_no == 'A001'
    assert record.last_invitation_at is None
    connection.db.execute("UPDATE clients SET line_user_id='U-spoof' WHERE id=1")
    assert repository.workspace_get(case).members[0].membership_status=='unknown'


def test_rebinding_never_reuses_old_group_membership_or_invitation(store):
    connection,repository=store;case=seed(connection,status='inviting')
    event(connection,1,case,'member_joined','U-c1')
    event(connection,2,case,'member_joined','U-s1')
    connection.db.execute("UPDATE line_order_group_bindings SET group_id='C-new',aggregate_version=2,last_invitation_at_utc='2026-10-15 01:30:00' WHERE case_no=?",(case,))
    connection.db.execute('INSERT INTO line_order_group_binding_events VALUES (?,?,?,?,?,?)',(2,case,'replaced','C-new',2,'2026-10-16 01:00:00'))
    record=repository.workspace_get(case)
    assert {member.membership_status for member in record.members}=={'pending'}
    assert record.last_invitation_at is None and record.latest_event.event_type=='replaced'
    event(connection,3,case,'member_joined','U-s1','2026-10-16 02:00:00')
    assert [member.membership_status for member in repository.workspace_get(case).members]==['pending','joined']


def test_current_assignments_include_multiple_staff_and_exclude_ended_assignment(store):
    connection,repository=store;case=seed(connection)
    connection.db.executemany('INSERT INTO staff (id,name,line_user_id) VALUES (?,?,?)',[(2,'支援月嫂','U-s2'),(3,'已結束月嫂','U-s3')])
    connection.db.executemany('INSERT INTO case_staff_assignments(case_no,staff_id,status) VALUES (?,?,?)',[(case,2,'planned'),(case,1,'active'),(case,3,'ended')])
    connection.db.execute("INSERT INTO line_identity_role_bindings VALUES ('staff','2','bound','U-s2')")
    members=repository.workspace_get(case).members
    assert len(members)==3 and {member.name for member in members}=={'客戶1','月嫂1','支援月嫂'}
    assert {member.membership_status for member in members}=={'pending'}


@pytest.mark.parametrize(
    'plan_state,latest_decision,latest_willingness,formal_binding,expected_name,expected_line_id',
    [
        ('proposed', 'accepted', None, None, '媒合月嫂', 'U-plan'),
        ('accepted', 'accepted', 'willing', None, '媒合月嫂', 'U-plan'),
        ('accepted', 'accepted', 'unwilling', None, None, None),
        ('proposed', 'declined', None, None, None, None),
        ('proposed', None, None, None, None, None),
        ('superseded', 'accepted', None, None, None, None),
        ('accepted', 'accepted', 'unwilling', 'U-formal', '正式指派月嫂', 'U-formal'),
        ('accepted', 'accepted', None, 'U-previous-binding', '正式指派月嫂', None),
        (None, None, None, None, '月嫂1', 'U-s1'),
    ],
)
def test_invitation_and_workspace_share_current_staff_scope(
    store: tuple[Connection, MySqlLineOrderGroupBindingRepository],
    plan_state: str | None,
    latest_decision: str | None,
    latest_willingness: str | None,
    formal_binding: str | None,
    expected_name: str | None,
    expected_line_id: str | None,
) -> None:
    connection, repository = store
    case_no = seed(connection)
    db = connection.db
    db.execute(
        "INSERT INTO client_deposit_settlement_projection (case_no, settlement_state, contracted_amount_ntd) VALUES (?,'settled',12000)",
        (case_no,),
    )
    db.executemany(
        'INSERT INTO staff (id,name,line_user_id) VALUES (?,?,?)',
        [(2, '媒合月嫂', 'U-plan'), (3, '正式指派月嫂', 'U-formal')],
    )
    db.execute("INSERT INTO line_identity_role_bindings VALUES ('staff','2','bound','U-plan')")
    if plan_state is not None:
        # A legacy order field and an earlier accepted response both remain on purpose.
        db.execute("INSERT INTO caregiver_matching_plans VALUES (1,?,NULL,'superseded')", (case_no,))
        db.execute('INSERT INTO caregiver_matching_plan_segments VALUES (10,1,1)')
        db.execute("INSERT INTO matching_response_events VALUES (1,1,NULL,'customer_decision','accepted','2026-11-18 10:00:00')")
        db.execute("INSERT INTO matching_response_events VALUES (4,1,10,'caregiver_willingness','unwilling','2026-11-20 10:00:00')")
        db.execute('INSERT INTO caregiver_matching_plans VALUES (2,?,?,?)',
                   (case_no, None if plan_state == 'superseded' else 1, plan_state))
        db.execute('INSERT INTO caregiver_matching_plan_segments VALUES (20,2,2)')
        if latest_decision is not None:
            db.execute("INSERT INTO matching_response_events VALUES (2,2,NULL,'customer_decision','accepted','2026-11-19 10:00:00')")
            db.execute("INSERT INTO matching_response_events VALUES (3,2,NULL,'customer_decision',?,'2026-11-19 10:00:00')", (latest_decision,))
        if latest_willingness is not None:
            # In the withdrawal case, the other segment is still eligible alone.
            segment_id = 21 if latest_willingness == 'unwilling' else 20
            if segment_id == 21:
                db.execute('INSERT INTO caregiver_matching_plan_segments VALUES (21,2,3)')
            earlier_willingness = 'willing' if latest_willingness == 'unwilling' else 'unwilling'
            db.executemany(
                "INSERT INTO matching_response_events VALUES (?,2,?,'caregiver_willingness',?,'2026-11-19 11:00:00')",
                [(5, segment_id, earlier_willingness), (6, segment_id, latest_willingness)],
            )
    if formal_binding is not None:
        db.execute('INSERT INTO scheduling_aggregates VALUES (?,7)', (case_no,))
        db.execute("INSERT INTO case_staff_assignments VALUES (?,3,'planned',7)", (case_no,))
        db.execute("INSERT INTO case_staff_assignments VALUES (?,1,'planned',6)", (case_no,))
        db.execute("INSERT INTO line_identity_role_bindings VALUES ('staff','3','bound',?)", (formal_binding,))

    record = repository.workspace_get(case_no)
    assert record is not None
    members = [member for member in record.members if member.role == 'staff']
    assert [member.name for member in members] == ([] if expected_name is None else [expected_name])

    audience_reader = MySqlOrdersLineAudienceAdapter(connection)
    if expected_line_id is None:
        with pytest.raises(LineOrderGroupAudienceNotReady) as error:
            audience_reader.get(case_no)
        assert error.value.affected_side == 'staff'
    else:
        audience = audience_reader.get(case_no)
        assert audience is not None
        assert audience.staff_line_user_ids == (LineUserId(expected_line_id),)


def test_missing_binding_evidence_is_unknown_and_unknown_actor_remains_unidentified(store):
    connection,repository=store;case=seed(connection)
    connection.db.execute('DELETE FROM line_order_group_binding_events')
    event(connection,1,case,'member_joined','U-unrelated')
    record=repository.workspace_get(case)
    assert record.bound_at is None and {member.membership_status for member in record.members}=={'unknown'}
    assert record.latest_event.participant_name is None and record.latest_event.participant_role is None
    assert repository.workspace_get('missing') is None


def test_event_sources_have_unique_keys_and_database_paging(store):
    connection,repository=store;case=seed(connection)
    event(connection,1,case,'member_joined','U-c1')
    first=repository.workspace_events(case,page=1,page_size=1)
    second=repository.workspace_events(case,page=2,page_size=1)
    assert (first.total,first.total_pages)==(2,2)
    assert first.items[0].event_key=='runtime:1' and second.items[0].event_key=='binding:1'
    assert first.items[0].participant_role=='customer' and second.items[0].participant_role is None


def make_application(repository):
    class UnitOfWork:
        order_groups=repository
        def __enter__(self): return self
        def __exit__(self,*_): return False
        def commit(self): raise AssertionError('workspace committed')
    return LineOrderGroupQueryApplication(UnitOfWork)


def make_client(monkeypatch,repository):
    app=FastAPI();app.include_router(line_order_groups.router)
    app.dependency_overrides[require_line_order_group_reader]=lambda:AdminPrincipal(7,'reader','工會人員','system_admin')
    monkeypatch.setattr(line_order_groups,'get_line_order_group_query_application',lambda:make_application(repository))
    return TestClient(app)


def test_http_workspace_is_typed_minimal_and_readonly(monkeypatch,store):
    connection,repository=store;case=seed(connection)
    event(connection,1,case,'invitation_relayed',None)
    client=make_client(monkeypatch,repository)
    listing=client.get('/api/v1/line/order-groups/workspace/numbered?search=001&status=bound&page_size=25')
    assert listing.status_code==200 and listing.json()['total']==1
    detail=client.get(f'/api/v1/line/order-groups/workspace/{case}')
    assert detail.status_code==200 and detail.json()==listing.json()['items'][0]
    events=client.get(f'/api/v1/line/order-groups/workspace/{case}/events/numbered')
    assert events.status_code==200 and events.json()['total']==2
    payload=listing.text+detail.text+events.text
    assert not any(value in payload for value in ['U-c1','U-s1','C-group-1','group_id','line_user_id','actor_id','fingerprint','invitation_url'])
    assert client.get('/api/v1/line/order-groups/workspace/missing').status_code==404
    assert client.get('/api/v1/line/order-groups/workspace/missing/events/numbered').status_code==404


def test_case_status_distinguishes_never_bound_released_bound_and_missing_orders(monkeypatch, store):
    connection, repository = store
    bound_case = seed(connection, 1, status='attention')
    released_case = seed(connection, 2)
    connection.db.execute("INSERT INTO orders(case_no) VALUES ('CASE-003')")
    connection.db.execute(
        "UPDATE line_order_group_bindings SET group_id=NULL,binding_status='released' WHERE case_no=?",
        (released_case,),
    )
    client = make_client(monkeypatch, repository)
    path = '/api/v1/line/order-groups'
    for case_no, status in ((bound_case, 'bound'), (released_case, 'unbound'), ('CASE-003', 'unbound')):
        response = client.get(f'{path}/{case_no}/status')
        assert response.status_code == 200
        assert response.json() == {'case_no': case_no, 'status': status}

    absent = client.get(f'{path}/MISSING/status')
    assert absent.status_code == 404
    assert absent.json()['detail']['error']['code'] == 'order_not_found'
    assert client.get(f'{path}/workspace/CASE-003').status_code == 404
    assert all(sql.lstrip().startswith(('SELECT', 'WITH')) for sql, _ in connection.executed)


@pytest.mark.parametrize('suffix',['numbered?page=0','numbered?page_size=201','numbered?status=unknown','numbered?search='+('x'*51),'CASE-001/events/numbered?page=0'])
def test_http_rejects_invalid_query_before_read(monkeypatch,store,suffix):
    connection,repository=store
    response=make_client(monkeypatch,repository).get('/api/v1/line/order-groups/workspace/'+suffix)
    assert response.status_code==422 and not connection.executed


def test_unprivileged_reader_cannot_open_workspace(store):
    connection,repository=store
    application=make_application(repository)
    actor=ActorContext('admin:7',())
    with pytest.raises(LineCapabilityDeniedError): application.workspace_list(actor,search=None,status=None,page=1,page_size=25)
    with pytest.raises(LineCapabilityDeniedError): application.workspace_get(actor,'CASE-001')
    with pytest.raises(LineCapabilityDeniedError): application.case_status(actor,'CASE-001')
    with pytest.raises(LineCapabilityDeniedError): application.workspace_events(actor,'CASE-001',page=1,page_size=25)
    assert not connection.executed


@pytest.fixture
def writable_group_workspace(monkeypatch):
    monkeypatch.delenv('DEPLOYMENT_PROFILE', raising=False)
    connection = Connection(writes=True)
    case = seed(connection, status='active')
    event(connection, 1, case, 'member_joined', 'U-c1')
    connection.db.executescript('''
        ALTER TABLE line_order_group_bindings ADD COLUMN invitation_url TEXT;
        ALTER TABLE line_order_group_bindings ADD COLUMN activated_at_utc TEXT;
        ALTER TABLE line_order_group_binding_events ADD COLUMN before_group_id TEXT;
        ALTER TABLE line_order_group_binding_events ADD COLUMN expected_version INT;
        ALTER TABLE line_order_group_binding_events ADD COLUMN actor_id TEXT;
        ALTER TABLE line_order_group_binding_events ADD COLUMN binding_fingerprint TEXT;
        ALTER TABLE line_order_group_binding_events ADD COLUMN idempotency_key TEXT;
        ALTER TABLE line_order_group_binding_events ADD COLUMN correlation_id TEXT;
        CREATE TABLE application_command_claims (
            idempotency_key TEXT PRIMARY KEY, command_family TEXT, aggregate_identity TEXT,
            command_fingerprint TEXT, correlation_id TEXT
        );
        CREATE TABLE admin_command_receipts (
            command_family TEXT, idempotency_key TEXT PRIMARY KEY, request_fingerprint TEXT,
            preview_fingerprint TEXT, actor TEXT, reason TEXT, result_snapshot TEXT
        );
        INSERT INTO line_order_group_participants VALUES ('CASE-001', 'customer', 'U-c1', 'joined', '2026-10-15 02:00:00', NULL);
        UPDATE line_order_group_bindings SET invitation_url='https://line.me/ti/g/private',
            activated_at_utc='2026-10-15 02:00:00', last_invitation_at_utc='2026-10-15 01:30:00';
    ''')
    connection.db.commit()
    repository = MySqlLineOrderGroupBindingRepository(connection)
    commits = []

    class UnitOfWork:
        order_groups = repository

        def __enter__(self): return self

        def __exit__(self, *_): connection.db.rollback()

        def commit(self):
            connection.db.commit()
            commits.append(True)

    try:
        yield connection, repository, LineOrderGroupAdminApplication(UnitOfWork), case, commits
    finally:
        connection.db.close()


def test_unbind_clears_current_group_and_retains_history(writable_group_workspace):
    connection, repository, application, case, commits = writable_group_workspace
    actor = ActorContext('admin:7', ('line.order_group.bind',))
    assert repository.workspace_get(case).group_bound
    result = application.unbind(UnbindLineOrderGroupCommand(case, ExpectedVersion(1), actor, CorrelationId('unbind-1')))
    assert (result.status.value, result.binding_version, result.group_bound) == ('unbound', 2, False)
    assert result.bound_at is None and result.last_invitation_at is None
    assert {member.membership_status for member in result.members} == {'unknown'}
    assert result.latest_event.event_type == 'released'
    assert repository.get_by_group('C-group-1') is None
    assert repository.get_invitation(case).invitation_url is None
    assert {item.event_type for item in repository.workspace_events(case, page=1, page_size=25).items} == {
        'bound', 'member_joined', 'released',
    }
    participant = connection.db.execute('SELECT invitation_status,joined_at_utc FROM line_order_group_participants').fetchone()
    assert tuple(participant) == ('pending', None)
    assert commits == [True]

    with pytest.raises(LineOrderGroupBindingConflict):
        application.unbind(UnbindLineOrderGroupCommand(case, ExpectedVersion(1), actor, CorrelationId('stale')))
    with pytest.raises(LineOrderGroupBindingConflict):
        application.unbind(UnbindLineOrderGroupCommand(case, ExpectedVersion(2), actor, CorrelationId('unbound')))
    assert commits == [True]


def test_unbind_rejects_missing_case_and_reader_without_mutation(writable_group_workspace):
    connection, _, application, case, commits = writable_group_workspace
    reader = ActorContext('admin:7', ('line.order_group.read',))
    with pytest.raises(LineCapabilityDeniedError):
        application.unbind(UnbindLineOrderGroupCommand(case, ExpectedVersion(1), reader, CorrelationId('denied')))
    assert connection.executed == []
    binder = ActorContext('admin:7', ('line.order_group.bind',))
    with pytest.raises(LineOrderGroupBindingNotFound):
        application.unbind(UnbindLineOrderGroupCommand('missing', ExpectedVersion(0), binder, CorrelationId('missing')))
    assert all(sql.startswith('SELECT') for sql, _ in connection.executed)
    assert commits == []


def test_http_unbind_uses_binder_capability_and_returns_safe_readback(monkeypatch, writable_group_workspace):
    from fastapi import HTTPException

    _, _, application, case, commits = writable_group_workspace
    monkeypatch.setattr(line_order_groups, 'get_line_order_group_admin_application', lambda: application)
    route = next(route for route in line_order_groups.router.routes if route.path.endswith('/unbind'))
    assert route.dependant.dependencies[0].call is require_line_order_group_binder
    principal = AdminPrincipal(7, 'binder', '工會人員', 'system_admin')
    body = line_order_groups.LineOrderGroupVersionRequest(expected_version=1)
    result = route.endpoint(body, case, principal)
    assert result.binding_version == 2 and not result.can_unbind and result.can_delete_history
    assert 'group_id' not in result.model_dump()
    with pytest.raises(HTTPException) as failure:
        route.endpoint(body, case, principal)
    assert failure.value.status_code == 409
    assert failure.value.detail['error']['code'] == 'line_order_group_binding_conflict'
    assert commits == [True]


def test_delete_history_physically_removes_only_unbound_case_history(writable_group_workspace):
    connection, repository, application, case, commits = writable_group_workspace
    neighbour = 'CASE-002'
    connection.db.execute('INSERT INTO orders(case_no) VALUES (?)', (neighbour,))
    connection.db.execute("INSERT INTO line_order_group_bindings(case_no,group_id,binding_status,aggregate_version) VALUES (?,'C-neighbour','bound',1)", (neighbour,))
    event(connection, 2, neighbour, 'member_joined', 'U-neighbour')
    connection.db.commit()
    actor = ActorContext('admin:7', ('line.order_group.bind',))
    application.unbind(UnbindLineOrderGroupCommand(case, ExpectedVersion(1), actor, CorrelationId('unbind')))
    command = DeleteLineOrderGroupHistoryCommand(case, ExpectedVersion(2), actor, CorrelationId('delete-history'))

    assert application.delete_history(command) == 3
    assert application.delete_history(command) == 3  # Retry returns the durable receipt.
    assert repository.get(case).version.value == 3
    assert repository.workspace_get(case) is None
    workspace = repository.workspace_list(search=None, status=None, page=1, page_size=25)
    assert [item.case_no for item in workspace.items] == [neighbour]
    for table in ('line_order_group_runtime_events', 'line_order_group_binding_events', 'line_order_group_participants'):
        assert connection.db.execute(f'SELECT COUNT(*) FROM {table} WHERE case_no=?', (case,)).fetchone()[0] == 0
    assert connection.db.execute('SELECT case_no FROM orders WHERE case_no=?', (case,)).fetchone()[0] == case
    assert repository.workspace_events(neighbour, page=1, page_size=25).total == 1
    assert connection.db.execute('SELECT COUNT(*) FROM admin_command_receipts').fetchone()[0] == 1


def test_delete_history_blocks_active_rebound_and_read_only(writable_group_workspace):
    _, repository, application, case, commits = writable_group_workspace
    binder = ActorContext('admin:7', ('line.order_group.bind',))
    reader = ActorContext('admin:8', ('line.order_group.read',))

    with pytest.raises(LineCapabilityDeniedError):
        application.delete_history(DeleteLineOrderGroupHistoryCommand(case, ExpectedVersion(1), reader, CorrelationId('denied')))
    with pytest.raises(LineOrderGroupBindingConflict):
        application.delete_history(DeleteLineOrderGroupHistoryCommand(case, ExpectedVersion(1), binder, CorrelationId('active')))
    with pytest.raises(LineOrderGroupBindingConflict):
        application.delete_history(DeleteLineOrderGroupHistoryCommand(case, ExpectedVersion(0), binder, CorrelationId('stale')))
    assert repository.workspace_events(case, page=1, page_size=25).total == 2
    assert not commits


def test_delete_history_route_requires_binder_and_returns_deleted_count(monkeypatch, writable_group_workspace):
    from fastapi import HTTPException

    _, repository, application, case, _ = writable_group_workspace
    monkeypatch.setattr(line_order_groups, 'get_line_order_group_admin_application', lambda: application)
    route = next(route for route in line_order_groups.router.routes if route.path.endswith('/delete-history'))
    assert route.dependant.dependencies[0].call is require_line_order_group_binder
    principal = AdminPrincipal(7, 'binder', '工會人員', 'system_admin')
    with pytest.raises(HTTPException) as active:
        route.endpoint(line_order_groups.LineOrderGroupVersionRequest(expected_version=1), case, principal)
    assert active.value.status_code == 409
    assert active.value.detail['error']['code'] == 'line_order_group_history_conflict'

    line_order_groups.unbind_order_group_workspace(line_order_groups.LineOrderGroupVersionRequest(expected_version=1), case, principal)
    receipt = route.endpoint(line_order_groups.LineOrderGroupVersionRequest(expected_version=2), case, principal)
    assert receipt.model_dump() == {'deleted_events': 3}
    assert repository.workspace_get(case) is None


def test_sync_members_projection_and_event_idempotency(monkeypatch, writable_group_workspace):
    from subsystems.line.order_group_contracts import SyncLineOrderGroupMembersCommand

    conn, repository, original, case, commits = writable_group_workspace
    audit = []
    checks = {"U-c1": "present", "U-s1": "unknown"}
    now = datetime(2026, 10, 15, 4, tzinfo=timezone.utc)
    factory = original._unit_of_work_factory
    factory.audit = SimpleNamespace(append=audit.append)
    app = LineOrderGroupAdminApplication(factory, lambda: now, lambda group, users: checks.copy())
    actor = ActorContext("admin:7", ("line.order_group.bind",))
    cmd = SyncLineOrderGroupMembersCommand(case, ExpectedVersion(1), actor, CorrelationId("member-sync-one"))

    result, unknown = app.sync_members(cmd)
    assert unknown == 1
    assert [(m.role, m.membership_status, m.line_bound) for m in result.members] == [
        ("customer", "joined", True), ("staff", "pending", True)
    ]
    assert result.status.value == "inviting"
    assert conn.db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 1
    checks["U-s1"] = "present"
    result, unknown = app.sync_members(replace(cmd, correlation_id=CorrelationId("member-sync-two")))
    assert unknown == 0 and result.status.value == "active"
    assert {m.membership_status for m in result.members} == {"joined"}
    assert conn.db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 2

    now = datetime(2026, 10, 15, 5, tzinfo=timezone.utc)
    checks["U-c1"] = "absent"
    result, unknown = app.sync_members(replace(cmd, correlation_id=CorrelationId("member-sync-three")))
    assert unknown == 0 and result.status.value == "attention"
    assert [m.membership_status for m in result.members] == ["left", "joined"]
    result, unknown = app.sync_members(replace(cmd, correlation_id=CorrelationId("member-sync-four")))
    assert conn.db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 3

    # A late webhook is older than the accepted leave and cannot restore it.
    assert not repository.record_membership_event(
        group_id="C-group-1", line_user_id=LineUserId("U-c1"), event_type="member_joined",
        idempotency_key=IdempotencyKey("late-message"), occurred_at=datetime(2026, 10, 15, 4, tzinfo=timezone.utc),
        only_if_changed=True, known_only=True,
    )
    now = datetime(2026, 10, 15, 6, tzinfo=timezone.utc)
    assert repository.record_membership_event(
        group_id="C-group-1", line_user_id=LineUserId("U-c1"), event_type="member_joined",
        idempotency_key=IdempotencyKey("ordinary-message"), occurred_at=now,
        only_if_changed=True, known_only=True,
    )
    assert not repository.record_membership_event(
        group_id="C-group-1", line_user_id=LineUserId("U-c1"), event_type="member_joined",
        idempotency_key=IdempotencyKey("ordinary-message"), occurred_at=now,
        only_if_changed=True, known_only=True,
    )
    assert repository.workspace_get(case).status.value == "active"
    assert conn.db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 4


def test_manual_sync_http_permissions_unknown_and_stale(monkeypatch, writable_group_workspace):
    conn, _, original, case, commits = writable_group_workspace
    factory = original._unit_of_work_factory
    called = []
    def check(group, users):
        called.append((group, users))
        return {user: "unknown" for user in users}
    app = LineOrderGroupAdminApplication(factory, member_presence_checker=check)
    monkeypatch.setattr(line_order_groups, "get_line_order_group_admin_application", lambda: app)
    route = next(route for route in line_order_groups.router.routes if route.path.endswith("/sync-members"))
    assert route.dependant.dependencies[0].call is require_line_order_group_binder
    server = FastAPI()
    server.include_router(line_order_groups.router)
    from fastapi import HTTPException
    def denied():
        raise HTTPException(status_code=403)
    server.dependency_overrides[require_line_order_group_binder] = denied
    client = TestClient(server)
    path = f"/api/v1/line/order-groups/workspace/{case}/sync-members"
    assert client.post(path, json={"expected_version":1}).status_code == 403
    server.dependency_overrides[require_line_order_group_binder] = lambda: AdminPrincipal(7, "binder", "工會人員", "system_admin")
    assert client.post(path, json={"expected_version":2}).status_code == 409
    assert called == []
    response = client.post(path, json={"expected_version":1})
    assert response.status_code == 200 and response.json()["unverified_count"] == 2
    assert not any(value in response.text for value in ["U-c1","U-s1","C-group-1","line_user_id","group_id"])
    assert not any(sql.startswith(("UPDATE", "INSERT")) for sql, _ in conn.executed)
    assert len(called) == 1


def test_sync_members_rejects_group_replacement_during_provider_check(writable_group_workspace):
    from subsystems.line.order_group_contracts import SyncLineOrderGroupMembersCommand
    conn, repository, original, case, commits = writable_group_workspace

    def changed(group, users):
        conn.db.execute("UPDATE line_order_group_bindings SET group_id='C-new',aggregate_version=2 WHERE case_no=?", (case,))
        conn.db.commit()
        return {user: "present" for user in users}

    app = LineOrderGroupAdminApplication(original._unit_of_work_factory, member_presence_checker=changed)
    actor = ActorContext("admin:7", ("line.order_group.bind",))
    with pytest.raises(LineOrderGroupBindingConflict, match="stale"):
        app.sync_members(SyncLineOrderGroupMembersCommand(case, ExpectedVersion(1), actor, CorrelationId("membership-race")))
    assert repository.get(case).group_id.value == "C-new"
    assert conn.db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 1
    assert commits == []


@pytest.mark.parametrize("second_staff_id,expected_staff", [(1, ("U-s1",)), (2, ("U-s1", "U-s2"))])
def test_accepted_matching_segments_count_people_not_segments(store, second_staff_id, expected_staff):
    connection, repository = store
    case = seed(connection)
    db = connection.db
    db.execute("INSERT INTO client_deposit_settlement_projection (case_no,settlement_state,contracted_amount_ntd) VALUES (?,'settled',12000)", (case,))
    db.execute("INSERT INTO staff (id,name,line_user_id) VALUES (2,'月嫂2','U-s2')")
    db.execute("INSERT INTO line_identity_role_bindings VALUES ('staff','2','bound','U-s2')")
    db.execute("INSERT INTO caregiver_matching_plans VALUES (1,?,1,'accepted')", (case,))
    db.execute("INSERT INTO caregiver_matching_plan_segments VALUES (10,1,1)")
    db.execute("INSERT INTO caregiver_matching_plan_segments VALUES (20,1,?)", (second_staff_id,))
    db.execute("INSERT INTO matching_response_events VALUES (1,1,NULL,'customer_decision','accepted','2026-10-14 10:00:00')")
    db.executemany(
        "INSERT INTO matching_response_events VALUES (?,1,?,'caregiver_willingness','willing','2026-10-14 11:00:00')",
        [(2, 10), (3, 20)],
    )
    record = repository.workspace_get(case)
    members = [member for member in record.members if member.role == "staff"]
    targets = [target.line_user_id.value for target in repository.membership_targets(case) if target.role == "staff"]
    audience = MySqlOrdersLineAudienceAdapter(connection).get(case)
    assert len(members) == len(expected_staff)
    assert {member.name for member in members} == {f"月嫂{user[-1]}" for user in expected_staff}
    assert all(member.line_bound for member in members)
    assert tuple(targets) == expected_staff
    assert tuple(user.value for user in audience.staff_line_user_ids) == expected_staff


@pytest.mark.parametrize("source", ["message", "manual_present"])
def test_same_joined_evidence_fences_older_absence_without_extra_history(writable_group_workspace, source):
    from subsystems.line.order_group_application import LineOrderGroupApplication
    from subsystems.line.order_group_contracts import SyncLineOrderGroupMembersCommand
    from domains.line.identities import LineSourceType

    conn, repository, original, case, commits = writable_group_workspace
    assert repository.workspace_get(case).members[0].membership_status == "joined"
    now = datetime(2026, 10, 15, 5, tzinfo=timezone.utc)
    factory = original._unit_of_work_factory
    factory.audit = SimpleNamespace(append=lambda *_: None)
    actor = ActorContext("admin:7", ("line.order_group.bind",))
    if source == "message":
        inbox = SimpleNamespace(event=SimpleNamespace(
            source=SimpleNamespace(source_type=LineSourceType.GROUP, source_id="C-group-1", user_id=LineUserId("U-c1")),
            event_id=SimpleNamespace(value="normal-newer"), occurred_at=now,
        ))
        with factory() as unit:
            LineOrderGroupApplication.recognize_group_message(inbox, unit)
            unit.commit()
    else:
        app = LineOrderGroupAdminApplication(factory, lambda: now, lambda *_: {"U-c1": "present"})
        app.sync_members(SyncLineOrderGroupMembersCommand(case, ExpectedVersion(1), actor, CorrelationId("present-newer")))
    assert conn.db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 1

    def manual_absent(at, key):
        app = LineOrderGroupAdminApplication(factory, lambda: at, lambda *_: {"U-c1": "absent"})
        return app.sync_members(SyncLineOrderGroupMembersCommand(case, ExpectedVersion(1), actor, CorrelationId(key)))[0]

    # An older present observation must not move the evidence watermark back.
    older = now.replace(hour=3)
    app = LineOrderGroupAdminApplication(factory, lambda: older, lambda *_: {"U-c1": "present"})
    app.sync_members(SyncLineOrderGroupMembersCommand(case, ExpectedVersion(1), actor, CorrelationId("older-present")))
    stale = manual_absent(now.replace(hour=4), "older-absence")
    assert stale.members[0].membership_status == "joined"
    assert conn.db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 1
    fresh = manual_absent(now.replace(hour=6), "newer-absence")
    assert fresh.members[0].membership_status == "left"
    assert fresh.status.value == "attention"
    assert conn.db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 2


def test_message_from_current_replacement_staff_repairs_missing_participant_not_old_staff(writable_group_workspace):
    from subsystems.line.order_group_application import LineOrderGroupApplication
    from domains.line.identities import LineSourceType
    conn, repository, original, case, _ = writable_group_workspace
    db = conn.db
    # Previous target has historic membership; terminal old assignment and
    # effective new assignment now point at a different bound caregiver.
    repository.sync_membership_targets(case, repository.membership_targets(case))
    db.execute("UPDATE line_order_group_participants SET invitation_status='joined',joined_at_utc='2026-10-15 02:00:00' WHERE line_user_id='U-s1'")
    db.execute("INSERT INTO staff (id,name,line_user_id) VALUES (2,'新月嫂','U-new')")
    db.execute("INSERT INTO line_identity_role_bindings VALUES ('staff','2','bound','U-new')")
    db.execute("INSERT INTO scheduling_aggregates VALUES (?,7)", (case,))
    db.executemany("INSERT INTO case_staff_assignments(case_no,staff_id,status,generation_id) VALUES (?,?,?,?)",
                   [(case,1,'ended',6), (case,2,'planned',7)])
    db.commit()
    assert [target.line_user_id.value for target in repository.membership_targets(case)] == ["U-c1","U-new"]
    assert [member.membership_status for member in repository.workspace_get(case).members] == ["joined","pending"]
    factory = original._unit_of_work_factory

    def message(user):
        inbox = SimpleNamespace(event=SimpleNamespace(
            source=SimpleNamespace(source_type=LineSourceType.GROUP, source_id="C-group-1", user_id=LineUserId(user)),
            event_id=SimpleNamespace(value=f"message-{user}"),
            occurred_at=datetime(2026, 10, 15, 5, tzinfo=timezone.utc),
        ))
        with factory() as unit:
            LineOrderGroupApplication.recognize_group_message(inbox, unit)
            unit.commit()

    for user in ("U-s1", "U-unrelated"):
        message(user)
    assert db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM line_order_group_participants WHERE line_user_id='U-unrelated'").fetchone()[0] == 0
    assert [member.membership_status for member in repository.workspace_get(case).members] == ["joined","pending"]

    message("U-new")
    record = repository.workspace_get(case)
    assert [(m.role,m.name,m.membership_status) for m in record.members] == [
        ("customer","客戶1","joined"),("staff","新月嫂","joined")
    ]
    assert record.status.value == "active"
    assert db.execute("SELECT invitation_status FROM line_order_group_participants WHERE line_user_id='U-new'").fetchone()[0] == "joined"
    assert db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 2
    message("U-new")
    assert db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 2


@pytest.mark.parametrize("invited,expected_status", [(True,"inviting"),(False,"bound")])
def test_workspace_status_projection_filters_and_pages_follow_current_participants(writable_group_workspace, invited, expected_status):
    from subsystems.line.order_group_application import LineOrderGroupApplication
    from domains.line.identities import LineSourceType
    conn, repository, original, case, _ = writable_group_workspace
    db = conn.db
    repository.sync_membership_targets(case, repository.membership_targets(case))
    db.execute("UPDATE line_order_group_participants SET invitation_status='joined',joined_at_utc='2026-10-15 02:00:00' WHERE case_no=?", (case,))
    if not invited:
        db.execute("UPDATE line_order_group_bindings SET last_invitation_at_utc=NULL WHERE case_no=?", (case,))
    assert repository.workspace_get(case).status.value == "active"
    db.execute("INSERT INTO staff (id,name,line_user_id) VALUES (2,'新月嫂','U-new')")
    db.execute("INSERT INTO line_identity_role_bindings VALUES ('staff','2','bound','U-new')")
    db.execute("INSERT INTO scheduling_aggregates VALUES (?,7)", (case,))
    db.executemany("INSERT INTO case_staff_assignments(case_no,staff_id,status,generation_id) VALUES (?,?,?,?)",
                   [(case,1,'ended',6), (case,2,'planned',7)])
    db.commit()
    conn.executed.clear()
    detail = repository.workspace_get(case)
    assert detail.status.value == expected_status
    assert [m.membership_status for m in detail.members] == ["joined","pending"]
    assert repository.workspace_list(search=None,status="active",page=1,page_size=1).total == 0
    filtered = repository.workspace_list(search=None,status=expected_status,page=1,page_size=1)
    assert filtered.total == 1 and filtered.items[0] == detail
    assert repository.workspace_list(search=None,status=expected_status,page=2,page_size=1).items == ()
    assert all(sql.startswith(("SELECT","WITH")) for sql,_ in conn.executed)
    assert db.execute("SELECT binding_status FROM line_order_group_bindings WHERE case_no=?", (case,)).fetchone()[0] == "active"

    # Same-state positive evidence repairs persisted projection too; no
    # duplicate event, and no write on the preceding workspace read.
    factory = original._unit_of_work_factory
    msg = SimpleNamespace(event=SimpleNamespace(
        source=SimpleNamespace(source_type=LineSourceType.GROUP, source_id="C-group-1", user_id=LineUserId("U-c1")),
        event_id=SimpleNamespace(value="new-existing-customer"), occurred_at=datetime(2026,10,15,5,tzinfo=timezone.utc),
    ))
    with factory() as unit:
        LineOrderGroupApplication.recognize_group_message(msg, unit)
        unit.commit()
    assert db.execute("SELECT binding_status FROM line_order_group_bindings WHERE case_no=?", (case,)).fetchone()[0] == expected_status
    assert db.execute("SELECT COUNT(*) FROM line_order_group_runtime_events").fetchone()[0] == 1
    msg.event.source.user_id = LineUserId("U-new")
    msg.event.event_id.value = "new-matching-caregiver"
    with factory() as unit:
        LineOrderGroupApplication.recognize_group_message(msg, unit)
        unit.commit()
    assert repository.workspace_get(case).status.value == "active"
    assert repository.workspace_list(search=None,status="active",page=1,page_size=1).total == 1
    db.execute("UPDATE line_order_group_participants SET invitation_status='failed' WHERE line_user_id='U-new'")
    db.commit()
    assert repository.workspace_get(case).status.value == "attention"
    assert repository.workspace_list(search=None,status="attention",page=1,page_size=1).total == 1


@pytest.mark.parametrize("status,group_id", [("unbound",None),("released",None),("replaced","C-group-1")])
def test_workspace_projection_preserves_noncurrent_binding_status(store, status, group_id):
    connection, repository = store
    case = seed(connection, status=status)
    connection.db.execute("UPDATE line_order_group_bindings SET group_id=? WHERE case_no=?", (group_id,case))
    event(connection, 1, case, "member_left", "U-c1")
    event(connection, 2, case, "member_joined", "U-s1")
    assert repository.workspace_get(case).status.value == status
    filtered = repository.workspace_list(search=None,status=status,page=1,page_size=1)
    assert filtered.total == 1 and filtered.items[0].status.value == status
