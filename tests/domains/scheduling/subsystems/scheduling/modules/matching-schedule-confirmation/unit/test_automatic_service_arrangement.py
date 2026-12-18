from datetime import date
from dataclasses import replace
from types import SimpleNamespace
from contextlib import nullcontext
import pytest

from domains.scheduling.assignment_plan import AssignmentPlanIntent, AssignmentPlanSegmentIntent
from infrastructure.mysql.automatic_service_arrangement_repository import (
    MySqlAutomaticServiceArrangementSource, OriginalArrangementSegment, original_first_schedule_intent,
    read_original_first_schedule, require_automatic_first_schedule_intent,
)
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import CorrelationId
from subsystems.jobs.command_application import DurableJobAcceptance
from subsystems.scheduling.assignment_plan_workflow import AssignmentPlanWorkflowError
from subsystems.scheduling.automatic_service_arrangement import AutomaticArrangementProposal, AutomaticServiceArrangement


class Source:
    def __init__(self, confirmed=True, assignments=0):
        intent = AssignmentPlanIntent((AssignmentPlanSegmentIntent(9, date(2026, 11, 1), date(2026, 11, 2), (date(2026, 11, 1), date(2026, 11, 2))),))
        self.proposal_value = AutomaticArrangementProposal('CASE-1', 7, 3, confirmed, assignments, intent)
        self.jobs = {}
        self.reservations = []

    def reserve_waiting_deposit(self, case_no):
        self.reservations.append(case_no)

    def proposal(self, *_args):
        return self.proposal_value

    def job_state(self, identity):
        return self.jobs.get(identity)

    def pending(self, after, limit):
        return (('CASE-1', 7),) if not after else ()


class Preview:
    def __init__(self):
        self.calls = 0
        self.blocked = False

    def preview(self, request):
        self.calls += 1
        if self.blocked:
            raise AssignmentPlanWorkflowError(TypedError(ErrorCategory.DOMAIN_BLOCKED, 'automatic_first_schedule_deposit_required', 'blocked', CorrelationId('test'), domain_blockers=('automatic_first_schedule_deposit_required',)))
        return SimpleNamespace(order_version=4, scheduling_version=2, client_finance_version=3, payroll_version=1, fingerprint=PreviewFingerprint('a' * 64))


class Jobs:
    def __init__(self, source):
        self.source = source
        self.commands = []

    def enqueue(self, command):
        self.commands.append(command)
        self.source.jobs[command.command_identity] = (command.job_id, 'queued')
        return DurableJobAcceptance(command.job_id, False)


def ports(**kwargs):
    source, preview = Source(**kwargs), Preview()
    jobs = Jobs(source)
    return AutomaticServiceArrangement(source, preview, jobs), source, preview, jobs


def test_query_never_enqueues_even_when_ready():
    app, source, preview, jobs = ports()
    assert app.query('CASE-1', 7).state == 'ready'
    assert preview.calls == 1
    assert jobs.commands == []
    assert source.reservations == []


def test_dispatch_does_not_recreate_old_waiting_confirmation_locks():
    app,source,_,jobs=ports()
    assert app.dispatch_case('CASE-1',7).state=='queued'
    assert source.reservations==[]
    assert len(jobs.commands)==1


def test_unsettled_deposit_does_not_preview_or_dispatch():
    app, _, preview, jobs = ports(confirmed=False)
    status = app.dispatch_case('CASE-1', 7)
    assert status.state == 'awaiting_conditions'
    assert status.blockers == ('automatic_first_schedule_deposit_required',)
    assert preview.calls == 0
    assert jobs.commands == []


def test_undated_assignment_uses_original_case_source_for_first_schedule(monkeypatch):
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module

    app, _, preview, jobs = ports()
    query = SimpleNamespace(assignment_plan=SimpleNamespace(
        effective_assignments=(SimpleNamespace(official_service_dates=()),),
    ))
    connection = SimpleNamespace(cursor=lambda: nullcontext(object()))
    app.source = MySqlAutomaticServiceArrangementSource(connection, SimpleNamespace(query=lambda case_no: query))
    app.source.job_state = lambda _identity: None
    monkeypatch.setattr(source_module, 'select_order', lambda *_args, **_kwargs: {'case_no': 'CASE-1'})
    monkeypatch.setattr(source_module, 'read_original_first_schedule', lambda *_args, **_kwargs: Source().proposal_value)
    status = app.dispatch_case('CASE-1', 7)
    assert status.state == 'queued'
    assert preview.calls == 1
    assert len(jobs.commands) == 1


def test_financial_gate_preserves_confirmation_and_resumes_on_fresh_facts():
    app, _, preview, jobs = ports()
    preview.blocked = True
    status = app.dispatch_case('CASE-1', 7)
    assert status.state == 'awaiting_conditions'
    assert status.blockers == ('automatic_first_schedule_deposit_required',)
    assert jobs.commands == []
    preview.blocked = False
    assert app.dispatch_case('CASE-1', 7).state == 'queued'
    assert len(jobs.commands) == 1


def test_repeated_discovery_keeps_one_canonical_identity_and_actor():
    app, _, _, jobs = ports()
    first = app.dispatch_case('CASE-1', 7)
    second = app.dispatch_case('CASE-1', 7)
    assert first.job_id == second.job_id
    assert len(jobs.commands) == 1
    command = jobs.commands[0]
    assert command.command_type == 'automatic_first_assignment_plan_apply'
    assert command.submitted_by == 'system:automatic-service-arrangement'
    assert command.payload['idempotency_key'] == command.command_identity
    assert command.payload['expected_scheduling_version'] == 2
    assert command.payload['expected_order_version'] == 4
    assert command.payload['expected_client_finance_version'] == 3
    assert command.payload['expected_payroll_version'] == 1
    assert command.payload['preview_fingerprint'] == 'a' * 64
    assert command.payload['case_no'] == 'CASE-1'
    assert command.payload['segments'][0]['official_service_dates'] == ['2026-11-01', '2026-11-02']


def test_existing_owner_assignments_are_effective_without_reapplication():
    app, _, preview, jobs = ports(assignments=1)
    assert app.dispatch_case('CASE-1', 7).state == 'effective'
    assert preview.calls == 0
    assert jobs.commands == []


def test_failed_command_is_not_blindly_reenqueued():
    app, source, _, jobs = ports()
    status = app.dispatch_case('CASE-1', 7)
    identity = jobs.commands[0].command_identity
    source.jobs[identity] = (status.job_id, 'failed')
    assert app.dispatch_case('CASE-1', 7).state == 'failed'
    assert len(jobs.commands) == 1


def test_original_case_calendar_preserves_weekly_holiday_and_special_rest():
    intent = original_first_schedule_intent(
        date(2030, 1, 4), 4, '週休2日', (date(2030, 1, 8),), (date(2030, 1, 7),),
        (OriginalArrangementSegment(9, date(2030, 1, 4), date(2030, 1, 11)),),
    )
    assert intent.segments[0].official_service_dates == tuple(date(2030, 1, day) for day in (4, 9, 10, 11))


def test_original_case_calendar_keeps_selected_staff_for_each_segment():
    intent = original_first_schedule_intent(
        date(2030, 1, 1), 4, '連續服務', (), (),
        (OriginalArrangementSegment(9, date(2030, 1, 1), date(2030, 1, 2)),
         OriginalArrangementSegment(10, date(2030, 1, 3), date(2030, 1, 4))),
    )
    assert tuple((segment.staff_id, segment.official_service_dates) for segment in intent.segments) == (
        (9, (date(2030, 1, 1), date(2030, 1, 2))),
        (10, (date(2030, 1, 3), date(2030, 1, 4))),
    )


def test_original_multi_staff_calendar_allows_gaps_containing_only_rest_days():
    intent = original_first_schedule_intent(
        date(2030, 1, 4), 2, '週休2日', (), (),
        (OriginalArrangementSegment(9, date(2030, 1, 4), date(2030, 1, 4)),
         OriginalArrangementSegment(10, date(2030, 1, 7), date(2030, 1, 7))),
    )
    assert intent.office_day_allocation is True
    assert tuple(segment.official_service_dates for segment in intent.segments) == (
        (date(2030, 1, 4),), (date(2030, 1, 7),),
    )


def test_only_server_automatic_handler_restores_daily_allocation_for_weekend_gaps():
    from api.dependencies.durable_job_handlers import _assignment_plan_request
    from subsystems.scheduling.automatic_service_arrangement import build_automatic_arrangement_command

    intent = original_first_schedule_intent(
        date(2030, 1, 4), 2, '週休2日', (), (),
        (OriginalArrangementSegment(9, date(2030, 1, 4), date(2030, 1, 4)),
         OriginalArrangementSegment(10, date(2030, 1, 7), date(2030, 1, 7))),
    )
    proposal = AutomaticArrangementProposal('CASE-1', 7, 3, True, 0, intent)
    command = build_automatic_arrangement_command(proposal, Preview().preview(None))
    request = _assignment_plan_request(command.payload, automatic_first_schedule=True)
    assert request.intent == intent
    assert 'automatic_first_schedule' not in command.payload
    assert 'office_day_allocation' not in command.payload
    with pytest.raises(ValueError):
        _assignment_plan_request(command.payload)


@pytest.mark.parametrize('segments', [
    (OriginalArrangementSegment(9, date(2030, 1, 1), date(2030, 1, 2)),),
    (OriginalArrangementSegment(9, date(2030, 1, 1), date(2030, 1, 3)),
     OriginalArrangementSegment(10, date(2030, 1, 3), date(2030, 1, 4))),
])
def test_incomplete_or_ambiguous_original_staffing_fails_explicitly(segments):
    with pytest.raises(ValueError, match='automatic_first_schedule_staffing_coverage_invalid'):
        original_first_schedule_intent(date(2030, 1, 1), 4, '連續服務', (), (), segments)


@pytest.mark.parametrize('field,value', [('case_no', 'CASE-2'), ('plan_id', 8), ('confirmed_version', 4)])
def test_automatic_identity_changes_with_current_case_plan_or_dates(field, value):
    app, source, _, jobs = ports()
    app.dispatch_case('CASE-1', 7)
    original = jobs.commands[0]
    source.proposal_value = replace(source.proposal_value, **{field: value})
    app.dispatch_case(source.proposal_value.case_no, source.proposal_value.plan_id)
    assert len(jobs.commands) == 2
    assert jobs.commands[1].command_identity != original.command_identity
    assert original.payload['preview_fingerprint'] == 'a' * 64
    assert jobs.commands[1].payload['idempotency_key'] == jobs.commands[1].command_identity


def test_changed_fingerprint_cannot_reuse_the_original_apply_identity():
    app, _, preview, jobs = ports()
    original_preview = preview.preview
    app.dispatch_case('CASE-1', 7)
    original = jobs.commands[0]
    def changed(request):
        result = original_preview(request)
        result.fingerprint = PreviewFingerprint('b' * 64)
        return result
    preview.preview = changed
    app.dispatch_case('CASE-1', 7)
    assert len(jobs.commands) == 2
    assert jobs.commands[1].command_identity != original.command_identity
    assert original.payload['preview_fingerprint'] == 'a' * 64
    assert jobs.commands[1].payload['preview_fingerprint'] == 'b' * 64


def test_job_success_without_owner_readback_is_not_effective_or_reenqueued():
    app, source, _, jobs = ports()
    queued = app.dispatch_case('CASE-1', 7)
    command = jobs.commands[0]
    source.jobs[command.command_identity] = (queued.job_id, 'succeeded')
    observed = app.dispatch_case('CASE-1', 7)
    assert observed.state == 'failed'
    assert observed.blockers == ('automatic_arrangement_result_requires_readback',)
    assert len(jobs.commands) == 1
    source.proposal_value = replace(source.proposal_value, assignment_count=1)
    assert app.query('CASE-1', 7).state == 'effective'
    assert app.query('CASE-1', 7).assignment_count == 1
    assert len(jobs.commands) == 1


class OriginalSourceCursor:
    def __init__(self, *, segment_end=date(2030, 1, 2), confirmed_dates=None):
        self.statements = []
        self.rows = []
        self.segment_end = segment_end
        self.confirmed_dates = confirmed_dates

    def execute(self, statement, _parameters=()):
        self.statements.append(statement)
        if 'FROM caregiver_matching_plans' in statement:
            self.rows = [{'id': 7, 'version': 3}]
        elif 'FROM caregiver_matching_plan_segments' in statement:
            self.rows = [{'staff_id': 9, 'assigned_start_date': date(2030, 1, 1), 'assigned_end_date': self.segment_end}]
        elif 'FROM confirmed_service_date_versions' in statement:
            self.rows = [] if self.confirmed_dates is None else [{'id': 12, 'version': 4}]
        elif 'FROM confirmed_service_date_days' in statement:
            self.rows = [{'service_date': day} for day in self.confirmed_dates]
        elif 'JOIN clients c' in statement:
            assert 'o.custom_rest_dates' in statement
            assert 'c.custom_rest_dates' not in statement
            self.rows = [{'service_type': '連續服務', 'custom_rest_dates': None}]
        else:
            raise AssertionError(statement)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


@pytest.mark.parametrize('lock', [False, True])
def test_original_source_only_requires_deposit_proof_and_original_case_data(monkeypatch, lock):
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module
    import infrastructure.mysql.client_payments_query_repository as payments_module

    cursor = OriginalSourceCursor()
    calls = []
    def deposit(_cursor, _order, *, lock):
        calls.append(lock)
        return True
    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', deposit)
    monkeypatch.setattr(source_module, 'MySqlSchedulingHolidayQuery', lambda _connection: SimpleNamespace(
        query=lambda *_args, **_kwargs: SimpleNamespace(holidays=()),
    ))
    proposal = read_original_first_schedule(None, cursor, {
        'case_no': 'CASE-1', 'status': '訂單成立', 'service_data_locked': False,
        'start_date': date(2030, 1, 1), 'service_days': 2,
    }, lock=lock)
    assert proposal.confirmed is True
    assert proposal.intent.segments[0].staff_id == 9
    assert calls == [lock]
    assert all(('FOR UPDATE' in statement) == lock for statement in cursor.statements)
    assert not any(token in statement for statement in cursor.statements
                   for token in ('contract_completed', 'commitment', 'service_start_request', 'customer_decision'))


def test_unpaid_case_does_not_attempt_execution_source(monkeypatch):
    import infrastructure.mysql.client_payments_query_repository as payments_module

    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_args, **_kwargs: False)
    cursor = OriginalSourceCursor()
    proposal = read_original_first_schedule(None, cursor, {
        'case_no': 'CASE-1', 'status': '訂單成立', 'service_data_locked': False,
    }, lock=False, expected_plan_id=7)
    assert proposal.confirmed is False
    assert proposal.intent is None
    assert cursor.statements == []


@pytest.mark.parametrize('lock', [False, True])
def test_original_source_preserves_an_explicit_actual_start(monkeypatch, lock):
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module
    import infrastructure.mysql.client_payments_query_repository as payments_module

    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(source_module, 'MySqlSchedulingHolidayQuery', lambda _connection: SimpleNamespace(
        query=lambda *_args, **_kwargs: SimpleNamespace(holidays=()),
    ))
    order = {
        'case_no': 'CASE-1', 'status': '訂單成立', 'service_data_locked': False,
        'start_date': date(2030, 1, 1), 'actual_start_date': date(2030, 1, 2), 'service_days': 2,
    }
    cursor = OriginalSourceCursor(segment_end=date(2030, 1, 3))
    proposal = read_original_first_schedule(None, cursor, order, lock=lock)

    assert proposal.intent.segments[0].official_service_dates == (date(2030, 1, 2), date(2030, 1, 3))
    assert order['actual_start_date'] == date(2030, 1, 2)
    assert all(('FOR UPDATE' in statement) == lock for statement in cursor.statements)

    with pytest.raises(ValueError, match='automatic_first_schedule_staffing_coverage_invalid'):
        read_original_first_schedule(None, OriginalSourceCursor(), order, lock=lock)
    assert order['actual_start_date'] == date(2030, 1, 2)


@pytest.mark.parametrize('lock', [False, True])
@pytest.mark.parametrize('actual_start', [None, date(2030, 1, 1)])
def test_original_source_preserves_current_confirmed_date_sequence(monkeypatch, lock, actual_start):
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module
    import infrastructure.mysql.client_payments_query_repository as payments_module

    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(source_module, 'MySqlSchedulingHolidayQuery',
                        lambda *_args: pytest.fail('confirmed dates must not be rebuilt from the default calendar'))
    dates = (date(2030, 1, 1), date(2030, 1, 3))
    cursor = OriginalSourceCursor(segment_end=dates[-1], confirmed_dates=dates)
    order = {
        'case_no': 'CASE-1', 'status': '訂單成立', 'service_data_locked': False,
        'start_date': date(2029, 12, 31), 'actual_start_date': actual_start, 'service_days': 2,
    }
    proposal = read_original_first_schedule(None, cursor, order, lock=lock)

    assert proposal.intent.segments[0].official_service_dates == dates
    assert not any('JOIN clients c' in statement for statement in cursor.statements)
    assert all(('FOR UPDATE' in statement) == lock for statement in cursor.statements)


@pytest.mark.parametrize('actual_start,confirmed_dates', [
    (date(2030, 1, 2), (date(2030, 1, 1), date(2030, 1, 3))),
    (None, ()),
    (None, (date(2030, 1, 1),)),
])
def test_conflicting_or_incomplete_date_authority_never_falls_back_to_original_dates(
    monkeypatch, actual_start, confirmed_dates,
):
    import infrastructure.mysql.client_payments_query_repository as payments_module

    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_args, **_kwargs: True)
    order = {
        'case_no': 'CASE-1', 'status': '訂單成立', 'service_data_locked': False,
        'start_date': date(2030, 1, 1), 'actual_start_date': actual_start, 'service_days': 2,
    }
    cursor = OriginalSourceCursor(segment_end=date(2030, 1, 3), confirmed_dates=confirmed_dates)
    with pytest.raises(ValueError, match='automatic_first_schedule_source_changed'):
        read_original_first_schedule(None, cursor, order, lock=True)

    assert order['actual_start_date'] == actual_start
    assert not any('JOIN clients c' in statement for statement in cursor.statements)


def test_original_source_reads_custom_rest_from_the_order_schema(monkeypatch):
    import sqlite3
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module
    import infrastructure.mysql.client_payments_query_repository as payments_module

    connection = sqlite3.connect(':memory:', detect_types=sqlite3.PARSE_DECLTYPES)
    connection.row_factory = sqlite3.Row
    connection.create_function('JSON_UNQUOTE', 1, lambda value: value)
    connection.executescript('''
        CREATE TABLE orders (case_no TEXT, custom_rest_dates TEXT);
        CREATE TABLE clients (case_no TEXT, service_type TEXT);
        CREATE TABLE caregiver_matching_plans (id INTEGER,case_no TEXT,version INTEGER,is_active INTEGER,status TEXT);
        CREATE TABLE caregiver_matching_plan_segments (id INTEGER,plan_id INTEGER,segment_order INTEGER,
            staff_id INTEGER,assigned_start_date DATE,assigned_end_date DATE);
        CREATE TABLE confirmed_service_date_versions (id INTEGER,case_no TEXT,version INTEGER,is_current INTEGER);
        CREATE TABLE confirmed_service_date_days (confirmed_version_id INTEGER,ordinal INTEGER,service_date DATE);
        CREATE TABLE order_lifecycle_state_events (id INTEGER,case_no TEXT,trigger_event TEXT,facts_snapshot TEXT);
        INSERT INTO orders VALUES ('CASE-1','["2030-01-02"]');
        INSERT INTO clients VALUES ('CASE-1','連續服務');
        INSERT INTO caregiver_matching_plans VALUES (7,'CASE-1',3,1,'accepted');
        INSERT INTO caregiver_matching_plan_segments VALUES (8,7,1,9,'2030-01-01','2030-01-03');
    ''')
    class Cursor:
        def __init__(self):
            self.cursor = connection.cursor()
        def execute(self, statement, parameters):
            self.cursor.execute(statement.replace('%s', '?'), parameters)
        def fetchall(self):
            return [dict(row) for row in self.cursor.fetchall()]
        def fetchone(self):
            row = self.cursor.fetchone()
            return dict(row) if row else None
    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(source_module, 'MySqlSchedulingHolidayQuery', lambda _connection: SimpleNamespace(
        query=lambda *_args, **_kwargs: SimpleNamespace(holidays=()),
    ))
    try:
        proposal = read_original_first_schedule(None, Cursor(), {
            'case_no': 'CASE-1', 'status': '訂單成立', 'service_data_locked': False,
            'start_date': date(2030, 1, 1), 'service_days': 2,
        }, lock=False)
        assert proposal.intent.segments[0].official_service_dates == (date(2030, 1, 1), date(2030, 1, 3))
    finally:
        connection.close()


def test_fresh_formal_schedule_stops_automatic_apply_before_source_or_write(monkeypatch):
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module

    cursor = SimpleNamespace(execute=lambda *_args: None, fetchone=lambda: {'id': 55})
    monkeypatch.setattr(source_module, 'select_order', lambda *_args, **_kwargs: {'case_no': 'CASE-1'})
    monkeypatch.setattr(source_module, 'read_original_first_schedule',
                        lambda *_args, **_kwargs: pytest.fail('existing formal schedule must be preserved'))
    with pytest.raises(ValueError, match='automatic_first_schedule_already_effective'):
        require_automatic_first_schedule_intent(None, cursor, 'CASE-1', Source().proposal_value.intent, lock=True)


def test_fresh_original_data_change_stops_automatic_apply(monkeypatch):
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module

    cursor = SimpleNamespace(execute=lambda *_args: None, fetchone=lambda: None)
    monkeypatch.setattr(source_module, 'select_order', lambda *_args, **_kwargs: {'case_no': 'CASE-1'})
    original = Source().proposal_value
    changed = replace(original, intent=AssignmentPlanIntent((
        AssignmentPlanSegmentIntent(10, date(2026, 11, 1), date(2026, 11, 2),
                                    (date(2026, 11, 1), date(2026, 11, 2))),
    )))
    monkeypatch.setattr(source_module, 'read_original_first_schedule', lambda *_args, **_kwargs: changed)
    with pytest.raises(ValueError, match='automatic_first_schedule_source_changed'):
        require_automatic_first_schedule_intent(None, cursor, 'CASE-1', original.intent, lock=True)


def _sqlite_matching_plan_connection(plan_status: str):
    import sqlite3

    connection = sqlite3.connect(':memory:', detect_types=sqlite3.PARSE_DECLTYPES)
    connection.row_factory = sqlite3.Row
    connection.create_function('JSON_UNQUOTE', 1, lambda value: value)
    connection.executescript('''
        CREATE TABLE orders (case_no TEXT, status TEXT, custom_rest_dates TEXT);
        CREATE TABLE clients (case_no TEXT, service_type TEXT);
        CREATE TABLE caregiver_matching_plans (id INTEGER,case_no TEXT,version INTEGER,is_active INTEGER,status TEXT);
        CREATE TABLE caregiver_matching_plan_segments (id INTEGER,plan_id INTEGER,segment_order INTEGER,
            staff_id INTEGER,assigned_start_date DATE,assigned_end_date DATE);
        CREATE TABLE confirmed_service_date_versions (id INTEGER,case_no TEXT,version INTEGER,is_current INTEGER);
        CREATE TABLE confirmed_service_date_days (confirmed_version_id INTEGER,ordinal INTEGER,service_date DATE);
        CREATE TABLE order_lifecycle_state_events (id INTEGER,case_no TEXT,trigger_event TEXT,facts_snapshot TEXT);
        CREATE TABLE order_service_data_locks (case_no TEXT);
        CREATE TABLE scheduling_aggregates (case_no TEXT, effective_generation_id INTEGER);
        CREATE TABLE staff_schedule (id INTEGER PRIMARY KEY, generation_id INTEGER, is_work_day INTEGER);
        INSERT INTO orders VALUES ('SYNTH-PLAN-01','洽談中','[]');
        INSERT INTO clients VALUES ('SYNTH-PLAN-01','連續服務');
        INSERT INTO caregiver_matching_plan_segments VALUES (91,73,1,9,'2030-01-01','2030-01-02');
    ''')
    connection.execute(
        "INSERT INTO caregiver_matching_plans VALUES (73,'SYNTH-PLAN-01',1,1,?)",
        (plan_status,),
    )

    class Cursor:
        def __init__(self):
            self.cursor = connection.cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.cursor.close()

        def execute(self, statement, parameters=()):
            self.cursor.execute(statement.replace('%s', '?').removesuffix(' FOR UPDATE'), parameters)

        def fetchall(self):
            return [dict(row) for row in self.cursor.fetchall()]

        def fetchone(self):
            row = self.cursor.fetchone()
            return dict(row) if row else None

    return connection, SimpleNamespace(cursor=Cursor), Cursor


def test_automatic_first_schedule_rejects_proposed_matching_plan_even_when_deposit_is_paid(monkeypatch):
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module
    import infrastructure.mysql.client_payments_query_repository as payments_module

    raw_conn, conn, cursor_cls = _sqlite_matching_plan_connection('proposed')
    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(source_module, 'MySqlSchedulingHolidayQuery', lambda _connection: SimpleNamespace(
        query=lambda *_args, **_kwargs: SimpleNamespace(holidays=()),
    ))
    try:
        source = MySqlAutomaticServiceArrangementSource(conn, SimpleNamespace())
        assert source.pending('', 50) == ()
        with pytest.raises(ValueError, match='automatic_first_schedule_staffing_source_invalid'):
            read_original_first_schedule(
                conn,
                cursor_cls(),
                {
                    'case_no': 'SYNTH-PLAN-01',
                    'status': '洽談中',
                    'service_data_locked': False,
                    'start_date': date(2030, 1, 1),
                    'service_days': 2,
                },
                lock=False,
            )
    finally:
        raw_conn.close()


def test_automatic_first_schedule_triggers_after_matching_plan_is_accepted(monkeypatch):
    import infrastructure.mysql.automatic_service_arrangement_repository as source_module
    import infrastructure.mysql.client_payments_query_repository as payments_module

    raw_conn, conn, cursor_cls = _sqlite_matching_plan_connection('proposed')
    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(source_module, 'MySqlSchedulingHolidayQuery', lambda _connection: SimpleNamespace(
        query=lambda *_args, **_kwargs: SimpleNamespace(holidays=()),
    ))
    try:
        raw_conn.execute("UPDATE caregiver_matching_plans SET status='accepted' WHERE id=73")
        source = MySqlAutomaticServiceArrangementSource(conn, SimpleNamespace())
        assert source.pending('', 50) == (('SYNTH-PLAN-01', 73),)
        proposal = read_original_first_schedule(
            conn,
            cursor_cls(),
            {
                'case_no': 'SYNTH-PLAN-01',
                'status': '洽談中',
                'service_data_locked': False,
                'start_date': date(2030, 1, 1),
                'service_days': 2,
            },
            lock=False,
            expected_plan_id=73,
        )
        assert proposal.confirmed is True
        assert proposal.plan_id == 73
        assert proposal.intent == AssignmentPlanIntent((
            AssignmentPlanSegmentIntent(
                9,
                date(2030, 1, 1),
                date(2030, 1, 2),
                (date(2030, 1, 1), date(2030, 1, 2)),
            ),
        ), office_day_allocation=True)
    finally:
        raw_conn.close()


@pytest.mark.parametrize(('changed_sql', 'error'), [
    ("UPDATE caregiver_matching_plans SET status='proposed' WHERE id=73", 'staffing_source_invalid'),
    ("UPDATE caregiver_matching_plans SET version=2 WHERE id=73", 'source_changed'),
    ("""UPDATE caregiver_matching_plans SET is_active=0 WHERE id=73;
        INSERT INTO caregiver_matching_plans VALUES (74,'SYNTH-PLAN-01',1,1,'accepted');
        INSERT INTO caregiver_matching_plan_segments
            VALUES (92,74,1,9,'2030-01-01','2030-01-02');""", 'source_changed'),
    ("""INSERT INTO scheduling_aggregates VALUES ('SYNTH-PLAN-01',7);
        INSERT INTO staff_schedule VALUES (1,7,1);""", 'already_effective'),
])
def test_queued_automatic_first_schedule_rechecks_accepted_plan_identity_under_lock(monkeypatch, changed_sql, error):
    from api.dependencies.durable_job_handlers import _assignment_plan_request
    from infrastructure.mysql import automatic_service_arrangement_repository as source_module
    from infrastructure.mysql import client_payments_query_repository as payments_module
    from subsystems.scheduling.automatic_service_arrangement import build_automatic_arrangement_command

    raw_conn, conn, cursor_cls = _sqlite_matching_plan_connection('accepted')
    order = {'case_no': 'SYNTH-PLAN-01', 'status': '洽談中', 'service_data_locked': False,
             'start_date': date(2030, 1, 1), 'service_days': 2}
    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_a, **_kw: True)
    monkeypatch.setattr(source_module, 'select_order', lambda *_a, **_kw: order)
    monkeypatch.setattr(source_module, 'MySqlSchedulingHolidayQuery', lambda _: SimpleNamespace(
        query=lambda *_a, **_kw: SimpleNamespace(holidays=()),
    ))
    try:
        with cursor_cls() as cursor:
            proposal = read_original_first_schedule(conn, cursor, order, lock=False)
        command = build_automatic_arrangement_command(proposal, Preview().preview(None))
        request = _assignment_plan_request(command.payload, automatic_first_schedule=True)
        with cursor_cls() as cursor:
            require_automatic_first_schedule_intent(
                conn, cursor, request.case_no, request.intent, lock=True,
                queued_identity=(request.idempotency_key, request.preview_fingerprint),
            )
        raw_conn.executescript(changed_sql)
        with cursor_cls() as cursor:
            with pytest.raises(ValueError, match=f'^automatic_first_schedule_{error}$'):
                require_automatic_first_schedule_intent(
                    conn, cursor, request.case_no, request.intent, lock=True,
                    queued_identity=(request.idempotency_key, request.preview_fingerprint),
                )
    finally:
        raw_conn.close()


@pytest.mark.parametrize('eligible', [False, True], ids=['unpaid', 'satisfied'])
def test_accepted_plan_does_not_replace_existing_deposit_eligibility(monkeypatch, eligible):
    from infrastructure.mysql import automatic_service_arrangement_repository as source_module
    from infrastructure.mysql import client_payments_query_repository as payments_module

    raw_conn, conn, _ = _sqlite_matching_plan_connection('accepted')
    order = {'case_no': 'SYNTH-PLAN-01', 'status': '洽談中', 'service_data_locked': False,
             'start_date': date(2030, 1, 1), 'service_days': 2}
    monkeypatch.setattr(payments_module, 'first_schedule_deposit_satisfied', lambda *_a, **_kw: eligible)
    monkeypatch.setattr(source_module, 'select_order', lambda *_a, **_kw: order)
    monkeypatch.setattr(source_module, 'MySqlSchedulingHolidayQuery', lambda _: SimpleNamespace(
        query=lambda *_a, **_kw: SimpleNamespace(holidays=()),
    ))
    app, _, preview, jobs = ports()
    app.source = MySqlAutomaticServiceArrangementSource(conn, SimpleNamespace(query=lambda _: SimpleNamespace(
        assignment_plan=SimpleNamespace(effective_assignments=()),
    )))
    def observed_job(identity):
        return ('existing-job', 'queued') if any(command.command_identity == identity for command in jobs.commands) else None
    app.source.job_state = observed_job
    try:
        first = app.dispatch_pending()
        second = app.dispatch_pending()
        assert len(jobs.commands) == int(eligible)
        assert bool(first) is eligible
        assert bool(second) is eligible  # count reports queued status, not newly created jobs
        if not eligible:
            assert preview.calls == 0
    finally:
        raw_conn.close()


def test_automatic_completed_replay_returns_stored_receipt_without_revalidating_plan(monkeypatch):
    from api.dependencies.durable_job_handlers import _assignment_plan_request
    from infrastructure.mysql import assignment_plan_repository as repo
    from subsystems.scheduling.assignment_plan_workflow import CommandClaimState
    from subsystems.scheduling.automatic_service_arrangement import build_automatic_arrangement_command

    ticket = build_automatic_arrangement_command(Source().proposal_value, Preview().preview(None))
    request = _assignment_plan_request(ticket.payload, automatic_first_schedule=True)
    row = {'case_no': request.case_no}
    observed = []
    cursor = SimpleNamespace(execute=lambda sql, args: observed.append((sql, args)), fetchone=lambda: row)
    instance = repo.MySqlAssignmentPlanRepository(SimpleNamespace(cursor=lambda: nullcontext(cursor)),
                                                  automatic_first_schedule=True)
    sent_receipt = object()
    monkeypatch.setattr(repo, 'ensure_scheduling_aggregate', lambda *_: None)
    monkeypatch.setattr(repo, '_locked_claim', lambda *_: object())
    monkeypatch.setattr(repo, '_claim_state', lambda *_: CommandClaimState.MATCHED)
    monkeypatch.setattr(repo, '_stored_receipt', lambda _: sent_receipt)
    monkeypatch.setattr(instance, '_require_automatic_source',
                        lambda *_a, **_kw: pytest.fail('stored receipt must not look at revised plan'))
    monkeypatch.setattr(repo, '_claim_command', lambda *_: pytest.fail('do not recreate existing claim'))
    result = instance.load_for_apply(request, (), request.preview_fingerprint)
    assert result.receipt is sent_receipt
    assert observed == [(repo._RECEIPT_SELECT_SQL, (request.idempotency_key.value,))]
