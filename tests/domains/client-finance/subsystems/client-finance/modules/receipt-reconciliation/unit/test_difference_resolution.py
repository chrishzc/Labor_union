import pytest
from domains.client_finance.difference_resolution import ClientDifferenceTarget,ClientDifferenceConflict,client_difference_options,merged_same_purpose_balance,require_client_disposition,plan_client_amount_change
from domains.client_finance.obligation_planning import (
    ClientFinanceDirection, ClientStagePlan, ExistingClientStageObligation, _build_stage_action, _stage_settled,
)
from domains.client_finance.reconciliation import PaymentStage
from shared_kernel.money import MoneyNTD


def target(kind='first',direction='receivable_from_client',remaining=100):
    return ClientDifferenceTarget('obligation',kind,direction,10000,9900,remaining)


def test_human_options_distinguish_customer_service_debt_from_overrefund_recovery():
    assert 'reduce_service_fee' in client_difference_options(target())
    options=client_difference_options(target('over_refund_correction'))
    assert 'absorb_overpayment' in options and 'loss' in options
    assert 'reduce_service_fee' not in options and 'union_bank_fee' not in options
    assert 'close_refund' not in client_difference_options(target())


@pytest.mark.parametrize('action',['loss','reduce_service_fee','union_bank_fee'])
def test_explicit_recognition_validates_amount_and_basis_instead_of_guessing_small_difference(action):
    assert require_client_disposition(target(),action,30,'人員確認')==70
    assert require_client_disposition(target(),action,30,'')==70
    assert require_client_disposition(target(),action,30,'   ')==70
    with pytest.raises(ClientDifferenceConflict):require_client_disposition(target(),action,101,'人員確認')
    with pytest.raises(ClientDifferenceConflict):require_client_disposition(target(),action,101,'')


def test_simple_close_is_only_a_whole_selected_customer_refund_and_paid_correction_is_separate():
    refund=target('refund','payable_to_client')
    assert require_client_disposition(refund,'close_refund',100,'')==0
    with pytest.raises(ClientDifferenceConflict):require_client_disposition(refund,'close_refund',50,'')
    with pytest.raises(ClientDifferenceConflict):require_client_disposition(target('salary','payable_to_client'),'close_refund',100,'')
    plan=plan_client_amount_change(target(remaining=0),9900,frozen=True)
    assert plan.separate_direction=='payable_to_client' and plan.separate_amount_ntd==100


@pytest.mark.parametrize(('frozen', 'paid', 'noncash', 'remaining', 'before', 'after', 'direction', 'amount'), (
    (False, 8000, 1000, 1000, 10000, 5000, 'payable_to_client', 3000),
    (True, 8000, 2000, 0, 10000, 5000, 'payable_to_client', 3000),
    (True, 0, 10000, 0, 10000, 5000, None, 0),
    (True, 8000, 2000, 0, 5000, 7000, 'receivable_from_client', 2000),
))
def test_stage_repricing_only_refunds_cash_and_uses_current_amount_for_later_changes(
    frozen, paid, noncash, remaining, before, after, direction, amount,
):
    source = ClientDifferenceTarget('obligation', 'first', 'receivable_from_client', before, paid, remaining, noncash)
    plan = plan_client_amount_change(source, after, frozen=frozen, cash_refund_only=True)
    assert plan.remaining_ntd == 0
    assert (plan.separate_direction, plan.separate_amount_ntd) == (direction, amount)


def test_service_shortening_preserves_manually_set_receivable_in_preview():
    stage = ClientStagePlan(PaymentStage.FIRST, (), MoneyNTD(5000), None)
    existing = ExistingClientStageObligation(
        'first', PaymentStage.FIRST, MoneyNTD(10000), MoneyNTD(8000), None, True,
        net_receipt_amount=MoneyNTD(8000), manual_amount=MoneyNTD(10000),
    )
    action = _build_stage_action('case', 'shorten', stage, existing)
    assert action.direction is ClientFinanceDirection.NO_FINANCE_CHANGE
    assert action.before_amount == action.after_amount == MoneyNTD(10000)
    assert not _stage_settled(stage, existing)


def test_persist_historical_source_amounts_passes_cash_refund_only_for_stage(monkeypatch):
    from types import SimpleNamespace
    from infrastructure.mysql import client_difference_repository as repo

    recorded = []
    monkeypatch.setattr(
        repo, '_set_client_amount',
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )
    monkeypatch.setattr(repo, '_amount_event', lambda *args, **kwargs: None)

    class Cursor:
        def __init__(self):
            self.answers = iter([
                {'aggregate_version': 2},
                {'status': '歷史訂單－服務中', 'actual_end_date': None},
                {'obligation_type': 'first'},
            ])

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=()):
            pass

        def fetchone(self):
            return next(self.answers)

    plan = SimpleNamespace(
        case_no='CASE-H1',
        client_changed=True,
        client_version=2,
        new_deposit=None,
        client_updates=(
            SimpleNamespace(identity='client-first:CASE-H1', computed=8400, before_computed=12000, effective=8400, before_effective=12000, mode='automatic'),
        ),
    )
    repo.persist_historical_source_amounts(
        SimpleNamespace(cursor=lambda: Cursor()), plan, 'admin', 'historical repricing', 'hist-key-1',
    )
    assert len(recorded) == 1
    assert recorded[0][1]['cash_refund_only'] is True
    assert recorded[0][1]['defer_case_refund'] is False


def test_merged_same_purpose_balance_net_zero_one_increase_one_decrease():
    # First stage drops 2,000, second rises 2,000 in one correction: net 0.
    assert merged_same_purpose_balance(((8000, 10000, 0), (12000, 10000, 0))) == 0


def test_merged_same_purpose_balance_zero_service_refunds_all_cash():
    assert merged_same_purpose_balance(((0, 35000, 0),)) == -35000


def test_merged_same_purpose_balance_scheme2_subsidy_is_not_client_cash():
    # Scheme 2 priority case: client cash 48,000 vs payable 44,000 -> 4,000.
    assert merged_same_purpose_balance(((44000, 48000, 0),)) == -4000
    # Subsidy 12,000 never enters stage cash: 36,000 cash still owes 8,000.
    assert merged_same_purpose_balance(((44000, 36000, 0),)) == 8000


def test_merged_same_purpose_balance_scheme1_deposit_excess():
    assert merged_same_purpose_balance(((3000, 5000, 0),)) == -2000


@pytest.fixture(autouse=True)
def _synthetic_subsidy_amount(monkeypatch: pytest.MonkeyPatch) -> None:
    from infrastructure.mysql import government_subsidy_period_repository as subsidy_owner
    from subsystems.government_subsidy.reconciliation_register_query import SubsidyReceivableEstimate

    def amount(
        connection: '_ReconcileCursor', case_no: str, *, lock: bool = False,
    ) -> SubsidyReceivableEstimate:
        assert isinstance(connection, _ReconcileCursor)
        return SubsidyReceivableEstimate(getattr(connection, 'subsidy', 0), None)

    monkeypatch.setattr(subsidy_owner, 'query_case_subsidy_amount', amount)


class _ReconcileCursor:
    """Synthetic cursor for once-per-case completed refund reconciliation."""

    def __init__(self, stages, cash, *, refunded=0, waived=0, pending=(), overage_refunded=0, overage_pending=()):
        self.connection = self
        self.subsidy = 0
        self.stages = stages
        self.cash = cash
        self.refunded = refunded
        self.waived = waived
        self.pending = list(pending)
        self.overage_refunded = overage_refunded
        self.overage_pending = list(overage_pending)
        self.statements = []
        self.rowcount = 1
        self.lastrowid = 41
        self._rows = []

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
        self.statements.append((sql, params))
        excludes_overage = 'client_receipt_overage_dispositions' in sql
        if "o.obligation_type IN ('deposit','first','second')" in sql:
            self._rows = list(self.stages)
        elif "o.obligation_type='refund'" in sql and "status='open'" in sql:
            self._rows = list(self.pending) if excludes_overage else list(self.pending) + list(self.overage_pending)
        elif "AS waived_ntd" in sql:
            self._rows = [{"waived_ntd": self.waived}] if self.waived else []
        elif "o.direction<>%s" in sql and "o.source_obligation_identity=%s" in sql:
            self._rows = []
        elif 'client_ledger_obligation_allocations' in sql and "o.obligation_type='refund'" in sql:
            amount = self.refunded if excludes_overage else self.refunded + self.overage_refunded
            self._rows = [{'amount': amount}]
        elif 'FROM client_finance_apply_receipts late JOIN client_ledger_entries e' in sql:
            self._rows = [{'amount': 0}]
        elif 'client_ledger_obligation_allocations' in sql:
            self._rows = [{'amount': self.cash[params[0]]}]
        elif 'client_finance_noncash_events' in sql:
            self._rows = [{'amount': 0}]
        else:
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


@pytest.mark.parametrize(('scheme', 'conflict', 'expected'), (
    ('unknown', False, None), ('split', True, None), ('split', False, (2400, True)),
    ('advance', False, (14400, False)), ('direct', False, (14400, False)),
))
def test_completed_refund_waits_for_effective_scheme(
    monkeypatch: pytest.MonkeyPatch, scheme: str, conflict: bool, expected: tuple[int, bool] | None,
) -> None:
    from types import SimpleNamespace
    from infrastructure.mysql import accounting_workspace_repository as workspace_owner
    from infrastructure.mysql.client_difference_repository import query_completed_refund_payable

    cursor = _ReconcileCursor((), {})
    cursor.subsidy = 12000
    evidence = SimpleNamespace(scheme=scheme, scheme_conflict=conflict, scheme_case_total_ntd=14400)

    def query(case_no: str, *, for_update: bool = False) -> SimpleNamespace:
        return evidence

    monkeypatch.setattr(workspace_owner, 'build_accounting_workspace',
                        lambda *args, **kwargs: SimpleNamespace(query=query))

    payable = query_completed_refund_payable(cursor, 'case', 14400)
    assert (None if payable is None else (payable.amount_ntd, payable.uses_split_self_pay)) == expected
    if scheme == 'split' and not conflict:
        assert query_completed_refund_payable(cursor, 'case', 2399) is None


def _stage(identity, kind, effective):
    return {
        'obligation_identity': identity, 'obligation_type': kind, 'status': 'open',
        'nominal': effective, 'control_effective': effective, 'case_no': 'case', 'due_date': None,
        'amount_due_ntd': 0,
    }


def _reconcile(cursor, *, before, frozen=()):
    from datetime import date
    from infrastructure.mysql.client_difference_repository import reconcile_completed_case_refund
    reconcile_completed_case_refund(
        cursor, 'case', before_effective=before, frozen_identities=set(frozen),
        key='key', actor='actor', reason='reason', version=3,
        formal_end_date=date(2026, 12, 20), require_amount_change=True,
    )


def test_reconcile_net_zero_correction_creates_no_refund():
    cursor = _ReconcileCursor(
        [_stage('case:first', 'first', 8000), _stage('case:second', 'second', 12000)],
        {'case:first': 10000, 'case:second': 10000},
    )
    _reconcile(cursor, before={'case:first': 10000, 'case:second': 10000})
    assert not any('INSERT INTO client_obligations' in sql for sql, _ in cursor.statements)


def test_reconcile_scheme2_creates_one_general_refund_due_next_month_15():
    cursor = _ReconcileCursor(
        [_stage('case:first', 'first', 44000)],
        {'case:first': 48000},
    )
    _reconcile(cursor, before={'case:first': 48000})
    inserts = [params for sql, params in cursor.statements if 'INSERT INTO client_obligations' in sql]
    assert len(inserts) == 1
    from datetime import date
    assert inserts[0][3] == 4000
    assert inserts[0][4] == date(2027, 1, 15)
    assert not any(
        'subsidy_return' in sql for sql, _ in cursor.statements
        if sql.startswith(('INSERT', 'UPDATE'))
    )


def test_reconcile_zero_service_completed_refunds_all_cash():
    cursor = _ReconcileCursor([_stage('case:deposit', 'deposit', 0)], {'case:deposit': 35000})
    _reconcile(cursor, before={'case:deposit': 35000})
    inserts = [params for sql, params in cursor.statements if 'INSERT INTO client_obligations' in sql]
    assert len(inserts) == 1 and inserts[0][3] == 35000


def test_reconcile_already_refunded_principal_is_not_refunded_twice():
    cursor = _ReconcileCursor(
        [_stage('case:first', 'first', 44000)], {'case:first': 48000}, refunded=4000,
    )
    _reconcile(cursor, before={'case:first': 48000})
    assert not any('INSERT INTO client_obligations' in sql for sql, _ in cursor.statements)


def test_reconcile_waived_principal_is_not_refunded():
    cursor = _ReconcileCursor(
        [_stage('case:first', 'first', 44000)], {'case:first': 48000}, waived=2000,
    )
    _reconcile(cursor, before={'case:first': 48000})
    inserts = [params for sql, params in cursor.statements if 'INSERT INTO client_obligations' in sql]
    assert len(inserts) == 1 and inserts[0][3] == 2000


def test_reconcile_refund_reversal_reopens_desired_pending():
    # Refunded principal netted to 0 by a reversal: the 4,000 is due again.
    cursor = _ReconcileCursor(
        [_stage('case:first', 'first', 44000)], {'case:first': 48000}, refunded=0,
    )
    _reconcile(cursor, before={'case:first': 48000})
    inserts = [params for sql, params in cursor.statements if 'INSERT INTO client_obligations' in sql]
    assert len(inserts) == 1 and inserts[0][3] == 4000


def _overage_pending(amount=2000):
    return {
        'obligation_identity': 'refund:overage:seed', 'amount_due_ntd': amount, 'nominal': amount,
        'source_obligation_identity': 'case:first', 'case_no': 'case', 'due_date': None,
    }


def test_reconcile_existing_overage_pending_is_not_changed():
    # Stage receivable equals allocated cash (44,000); the 2,000 bank
    # overage was never allocated to the stage and stays with its owner.
    cursor = _ReconcileCursor(
        [_stage('case:first', 'first', 44000)], {'case:first': 44000},
        overage_pending=(_overage_pending(),),
    )
    _reconcile(cursor, before={'case:first': 46000})
    assert not any('INSERT INTO client_obligations' in sql for sql, _ in cursor.statements)
    assert not any(
        'UPDATE client_obligations SET amount_due_ntd' in sql for sql, _ in cursor.statements
    )


def test_reconcile_paid_overage_does_not_offset_correction_refund():
    cursor = _ReconcileCursor(
        [_stage('case:first', 'first', 44000)], {'case:first': 48000}, overage_refunded=2000,
    )
    _reconcile(cursor, before={'case:first': 48000})
    inserts = [params for sql, params in cursor.statements if 'INSERT INTO client_obligations' in sql]
    assert len(inserts) == 1 and inserts[0][3] == 4000


def test_reconcile_overage_and_correction_refund_coexist():
    cursor = _ReconcileCursor(
        [_stage('case:first', 'first', 44000)], {'case:first': 48000},
        overage_pending=(_overage_pending(),),
    )
    _reconcile(cursor, before={'case:first': 48000})
    inserts = [params for sql, params in cursor.statements if 'INSERT INTO client_obligations' in sql]
    assert len(inserts) == 1 and inserts[0][3] == 4000
    assert not any(
        'UPDATE client_obligations SET amount_due_ntd' in sql for sql, _ in cursor.statements
    )
    exclusion_queries = [
        sql for sql, _ in cursor.statements if 'client_receipt_overage_dispositions' in sql
    ]
    assert len(exclusion_queries) == 3


def test_completed_service_end_gate_excludes_cancelled_zero_service():
    from datetime import date
    from infrastructure.mysql.client_difference_repository import _completed_service_end

    class Cursor:
        def __init__(self, row):
            self.row = row

        def execute(self, sql, params=()):
            pass

        def fetchone(self):
            return self.row

    assert _completed_service_end(Cursor({'status': '訂單取消', 'actual_end_date': date(2026, 12, 20)}), 'case') is None
    assert _completed_service_end(Cursor({'status': '服務中', 'actual_end_date': date(2026, 12, 20)}), 'case') is None
    assert _completed_service_end(Cursor({'status': '訂單完成', 'actual_end_date': date(2026, 12, 20)}), 'case') == date(2026, 12, 20)
    assert _completed_service_end(Cursor({'status': '歷史訂單－服務完成', 'actual_end_date': '2026-12-20'}), 'case') == date(2026, 12, 20)


def test_persist_historical_completed_case_reconciles_once_after_all_stages(monkeypatch):
    from datetime import date
    from types import SimpleNamespace
    from infrastructure.mysql import client_difference_repository as repo

    recorded = []
    reconciled = []
    monkeypatch.setattr(repo, '_set_client_amount', lambda *args, **kwargs: recorded.append((args, kwargs)))
    monkeypatch.setattr(repo, '_amount_event', lambda *args, **kwargs: None)
    monkeypatch.setattr(repo, '_completed_service_end', lambda cursor, case_no: date(2026, 12, 20))
    monkeypatch.setattr(repo, '_stage_snapshot', lambda cursor, case_no: ({'a': 10000, 'b': 10000}, set()))
    monkeypatch.setattr(repo, 'reconcile_completed_case_refund', lambda *args, **kwargs: reconciled.append((args, kwargs)))

    class Cursor:
        def __init__(self):
            self.answers = iter([{'aggregate_version': 2}, {'obligation_type': 'first'}, {'obligation_type': 'second'}])

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=()):
            pass

        def fetchone(self):
            return next(self.answers)

    plan = SimpleNamespace(
        case_no='CASE-H2', client_changed=True, client_version=2, new_deposit=None,
        client_updates=(
            SimpleNamespace(identity='a', computed=8000, before_computed=10000, effective=8000, before_effective=10000, mode='automatic'),
            SimpleNamespace(identity='b', computed=12000, before_computed=10000, effective=12000, before_effective=10000, mode='automatic'),
        ),
    )
    repo.persist_historical_source_amounts(
        SimpleNamespace(cursor=lambda: Cursor()), plan, 'admin', 'historical repricing', 'hist-key-2',
    )
    assert len(recorded) == 2
    assert all(item[1]['defer_case_refund'] is True for item in recorded)
    assert len(reconciled) == 1
    assert reconciled[0][1]['require_amount_change'] is True


def test_terms_completion_correction_gate():
    from datetime import date, datetime, timezone, timedelta
    from types import SimpleNamespace
    from domains.orders.lifecycle import OrderLifecycleStatus
    from subsystems.orders.terms_workflow import (
        _completion_correction_end_date, _defer_refund_until_completion,
    )

    taipei = timezone(timedelta(hours=8))
    end = date(2026, 12, 3)

    def preview(status, completion_instant=None, end_date=None):
        return SimpleNamespace(lifecycle_impact=SimpleNamespace(
            after_status=status, actual_end_date=end_date or end, completion_instant=completion_instant,
        ))

    ordinary = SimpleNamespace(allow_started_service_change=False)
    early_finish = SimpleNamespace(allow_started_service_change=True)
    assert _completion_correction_end_date(preview(OrderLifecycleStatus.COMPLETED), ordinary) == end
    assert _completion_correction_end_date(preview(OrderLifecycleStatus.HISTORICAL_SERVICE_COMPLETED), ordinary) == end
    assert _completion_correction_end_date(preview(OrderLifecycleStatus.IN_SERVICE), early_finish) is None
    assert _completion_correction_end_date(preview(OrderLifecycleStatus.IN_SERVICE), ordinary) is None
    assert _completion_correction_end_date(preview(OrderLifecycleStatus.CANCELLED), early_finish) is None
    assert _defer_refund_until_completion(preview(OrderLifecycleStatus.IN_SERVICE), early_finish) is True
    assert _defer_refund_until_completion(preview(OrderLifecycleStatus.IN_SERVICE), ordinary) is False
    assert _defer_refund_until_completion(preview(OrderLifecycleStatus.COMPLETED), early_finish) is False

    # Counterexample: saved on 12/2, shortened schedule ends 12/3 17:00.
    # The completion instant has not passed, so no refund yet.
    future = preview(
        OrderLifecycleStatus.IN_SERVICE, datetime(2026, 12, 3, 17, tzinfo=taipei),
    )
    saved_12_2 = datetime(2026, 12, 2, 12, tzinfo=taipei)
    assert _completion_correction_end_date(future, early_finish, saved_12_2) is None
    assert _defer_refund_until_completion(future, early_finish, saved_12_2) is True

    # Elapsed: saved on 10/6 at noon, replacement schedule ended 10/5
    # 17:00. The last formal shift has ended, so this Apply reconciles.
    elapsed = preview(
        OrderLifecycleStatus.IN_SERVICE, datetime(2026, 10, 5, 17, tzinfo=taipei), date(2026, 10, 5),
    )
    saved_10_6 = datetime(2026, 10, 6, 12, tzinfo=taipei)
    assert _completion_correction_end_date(elapsed, early_finish, saved_10_6) == date(2026, 10, 5)
    assert _defer_refund_until_completion(elapsed, early_finish, saved_10_6) is False
    assert _completion_correction_end_date(elapsed, ordinary, saved_10_6) is None


class _CompletionCursor(_ReconcileCursor):
    """Cursor for the completion-owner reconcile: order, account, stages."""

    def __init__(self, status, stages, cash, *, refunded=0, pending=()):
        super().__init__(stages, cash, refunded=refunded, pending=pending)
        self.status = status

    def execute(self, sql, params=()):
        if 'FROM orders WHERE case_no' in sql:
            self.statements.append((sql, params))
            from datetime import date
            self._rows = [{'status': self.status, 'actual_end_date': date(2026, 12, 3)}]
        elif 'client_finance_accounts WHERE case_no' in sql and 'SELECT' in sql:
            self.statements.append((sql, params))
            self._rows = [{'aggregate_version': 7}]
        elif 'client_obligations WHERE source_obligation_identity' in sql:
            self.statements.append((sql, params))
            self._rows = []
        else:
            super().execute(sql, params)


def _completion_reconcile(cursor):
    from infrastructure.mysql.client_difference_repository import reconcile_refund_at_service_completion
    return reconcile_refund_at_service_completion(
        cursor, 'case', key='completion-key', actor='actor', reason='reason',
    )


def test_shortened_but_not_yet_completed_creates_no_pending_refund():
    cursor = _CompletionCursor(
        '服務中', [_stage('case:first', 'first', 44000)], {'case:first': 48000},
    )
    assert _completion_reconcile(cursor) is False
    assert not any('INSERT INTO client_obligations' in sql for sql, _ in cursor.statements)


def test_formal_early_completion_creates_refund_once():
    cursor = _CompletionCursor(
        '訂單完成', [_stage('case:first', 'first', 44000)], {'case:first': 48000},
    )
    assert _completion_reconcile(cursor) is True
    inserts = [params for sql, params in cursor.statements if 'INSERT INTO client_obligations' in sql]
    assert len(inserts) == 1 and inserts[0][3] == 4000
    from datetime import date
    assert inserts[0][4] == date(2027, 1, 15)
    # Replay after the refund exists: desired equals pending, no duplicate.
    pending = [{
        'obligation_identity': inserts[0][0], 'amount_due_ntd': 4000, 'nominal': 4000,
        'source_obligation_identity': 'case:first', 'case_no': 'case', 'due_date': date(2027, 1, 15),
    }]
    replay = _CompletionCursor(
        '訂單完成', [_stage('case:first', 'first', 44000)], {'case:first': 48000}, pending=pending,
    )
    assert _completion_reconcile(replay) is False
    assert not any('INSERT INTO client_obligations' in sql for sql, _ in replay.statements)



@pytest.mark.parametrize(
    ('unpaid', 'received', 'open_refund', 'refunded', 'subsidy_conflict', 'expected'),
    [
        (0, 0, 0, 0, False, True),
        (0, 6000, 6000, 0, False, True),
        (0, 6000, 4000, 2000, False, True),
        (0, 6000, 0, 6000, False, True),
        (9600, 6000, 6000, 0, False, False),
        (0, 6000, 0, 0, False, False),
        (0, 6000, 6000, 0, True, False),
        (0, -1, 0, 0, False, False),
    ],
)
def test_full_subsidy_client_cash_reconciled(unpaid, received, open_refund, refunded, subsidy_conflict, expected):
    from domains.client_finance.subsidy_coverage import is_full_subsidy_client_cash_reconciled

    assert is_full_subsidy_client_cash_reconciled(
        unpaid_receivable_ntd=unpaid, net_received_ntd=received, open_general_refund_ntd=open_refund,
        net_general_refunded_ntd=refunded, has_subsidy_return_conflict=subsidy_conflict,
    ) is expected


@pytest.mark.parametrize(
    ('received', 'open_refund', 'unsupported', 'should_reconcile'),
    [
        (6000, 0, False, True),
        (6000, 6000, False, False),
        (4000, 6000, False, True),
        (0, 0, False, False),
        (6000, 0, True, False),
    ],
)
def test_full_subsidy_completion_reconciles_only_changed_supported_cash(
    monkeypatch, received, open_refund, unsupported, should_reconcile,
):
    from unittest.mock import Mock
    from infrastructure.mysql import client_difference_repository, client_payments_query_repository
    from infrastructure.mysql.automatic_client_accounting import synchronize_client_refund_at_completion
    from domains.client_finance.subsidy_coverage import FullSubsidyClientCash
    from subsystems.client_finance.case_accounting_query import ClientCasePaymentTerms

    cash = FullSubsidyClientCash(0, received, open_refund, 0, False, unsupported)
    terms = ClientCasePaymentTerms(full_subsidy_eligibility=True, full_subsidy_client_cash=cash)
    reconcile = Mock()
    cursor = Mock()
    monkeypatch.setattr(client_payments_query_repository, 'query_case_payment_terms', Mock(return_value=terms))
    monkeypatch.setattr("infrastructure.mysql.accounting_freeze.has_root_accounting_marker", lambda *a, **k: False)
    monkeypatch.setattr("infrastructure.mysql.accounting_freeze.has_client_manual_override", lambda *a, **k: False)
    monkeypatch.setattr(client_difference_repository, 'reconcile_refund_at_service_completion', reconcile)

    synchronize_client_refund_at_completion(
        cursor, 'case', key='completion', actor='actor', reason='', accounting_intervened=True,
    )

    if should_reconcile:
        reconcile.assert_called_once_with(
            cursor, 'case', key='completion', actor='actor', reason='', force_zero_client_payable=True,
        )
    else:
        reconcile.assert_not_called()
