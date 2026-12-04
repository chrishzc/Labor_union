"""
File: test_staff_payout_repository_recovery.py
Description: 驗證銀行來源帳戶投影與 recovery producer 的 canonical Finance Import row identity。
"""

from __future__ import annotations

import pytest
from datetime import date

from domains.staff_payables.reconciliation import (
    StaffOverpaymentRecoveryCandidate,
    StaffPayableStatus,
    StaffPayoutCandidate,
    StaffPayoutDifferenceMode,
    StaffPayoutEventStatus,
    StaffPayoutEventType,
    StaffPayoutLedgerEventCandidate,
    StaffPayableFacts,
    build_staff_payout_candidate,
)
from infrastructure.mysql.staff_payout_repository import (
    MySqlStaffPayoutRepository,
    _bank_facts_version,
    _load_selected_bank_rows,
    _load_bank_accounts,
    _outgoing_bank_fact,
    _upsert_projection,
    _verify_taishin_memo_recipients,
)
from shared_kernel.fingerprints import PreviewFingerprint
from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
from shared_kernel.money import MoneyNTD
from subsystems.staff_payables.payout_reconciliation import (
    StaffPayoutApplyRequest,
    StaffPayoutSelection,
)


@pytest.mark.parametrize("rows,obligations,code", [
    ([{"format_id": "legacy"}], [{}], "staff_subsidy_split_bank_source_unconfirmed"),
    ([{"format_id": "sinopac"}, {"format_id": "taishin"}], [{}], "staff_subsidy_split_selection_invalid"),
    ([{"format_id": "sinopac"}], [{}, {}], "staff_subsidy_split_selection_invalid"),
])
def test_subsidy_split_distinguishes_source_not_confirmed_from_invalid_selection(rows, obligations, code):
    # Invalid facts must be diagnosed before a database read or mutation.
    with pytest.raises(ValueError, match=f"^{code}$"):
        MySqlStaffPayoutRepository(None)._prepare_subsidy_split(None, rows, obligations, (), False)


def test_confirmed_subsidy_installments_fill_client_due_from_completion_only_when_root_undated():
    from domains.payroll.installments import confirmed_subsidy_installments

    completed_on = date(2026, 8, 20)
    filled = confirmed_subsidy_installments(48000, 12000, None, completed_on)
    assert [(portion.funding_kind, portion.amount, portion.due_date) for portion in filled] == [
        ("client", 36000, date(2026, 9, 15)),
        ("subsidy", 12000, date(2026, 10, 15)),
    ]

    preserved = confirmed_subsidy_installments(48000, 12000, date(2026, 9, 20), completed_on)
    assert preserved[0].due_date == date(2026, 9, 20)
    assert preserved[1].due_date == date(2026, 10, 15)


class _Cursor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, statement, params=()) -> None:
        self.calls.append((statement, tuple(params)))


@pytest.mark.parametrize(
    "obligation,net_paid,balance,status",
    [
        (0, 0, 0, StaffPayableStatus.COMPLETED),
        (0, 300, -300, StaffPayableStatus.ANOMALY),
        (1000, 0, 1000, StaffPayableStatus.PAYABLE),
        (1000, 300, 700, StaffPayableStatus.PARTIALLY_PAID),
        (1000, 1000, 0, StaffPayableStatus.COMPLETED),
    ],
)
def test_payable_projection_persists_balance_and_status(obligation, net_paid, balance, status):
    cursor = _Cursor()
    _upsert_projection(
        cursor,
        {
            "obligation_identity": "obligation:1",
            "staff_id": 7,
            "obligation_amount_ntd": obligation,
            "net_paid_ntd": net_paid,
            "current_event_id": 12,
        },
        version=3,
    )
    (_, params), = cursor.calls
    assert params[2:6] == (obligation, net_paid, balance, status.value)


@pytest.mark.parametrize('lock', [False, True])
@pytest.mark.parametrize('occurred_on,currency,code', [
    (None, 'TWD', 'bank_transaction_date_missing'),
    (date(2026, 11, 8), 'USD', 'bank_currency_not_twd'),
])
def test_staff_payout_source_reason_is_specific_for_preview_and_fresh_apply(lock, occurred_on, currency, code):
    from types import SimpleNamespace
    repository = MySqlStaffPayoutRepository(object())
    selection = SimpleNamespace(event_type=StaffPayoutEventType.PAYOUT)
    with pytest.raises(ValueError, match=code):
        repository._assemble_facts(object(), selection, 7, 0,
            ({'transaction_date': occurred_on, 'currency': currency},), (), lock)


@pytest.mark.parametrize("lock", [False, True])
@pytest.mark.parametrize("scheme,reason", [
    ("direct", "subsidy_direct_arrangement_active"),
    (None, "full_subsidy_scheme_required"),
    ("advance", "full_subsidy_scheme_required"),
])
def test_full_subsidy_payout_requires_confirmed_split(monkeypatch, lock, scheme, reason):
    from decimal import Decimal
    from infrastructure.mysql import client_payments_query_repository
    from subsystems.client_finance.case_accounting_query import ClientCaseFunding, ClientCasePaymentTerms

    class Cursor(_Cursor):
        def fetchall(self):
            return ()

    terms = ClientCasePaymentTerms(ClientCaseFunding("CASE", "原住民", Decimal(80), Decimal(80), 28000))
    monkeypatch.setattr(client_payments_query_repository, "query_case_payment_terms", lambda *args: terms)
    repository = MySqlStaffPayoutRepository(object())
    selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, ("33",), ("obligation:1",))
    bank_rows = ({"id": 33, "format_id": "sinopac", "transaction_date": date(2026, 11, 8),
                  "currency": "TWD", "debit": 10000},)
    obligation_rows = ({"obligation_identity": "obligation:1", "staff_id": 7, "amount_due_ntd": 28000,
                        "case_no": "CASE", "subsidy_plan_scheme": scheme},)
    with pytest.raises(ValueError, match=reason):
        repository._assemble_facts(Cursor(), selection, 7, 0, bank_rows, obligation_rows, lock)


@pytest.mark.parametrize('paid,client_remaining,subsidy_remaining', [
    ((), 18000, 12000),
    (({'format_id': 'sinopac', 'settled_ntd': 18000},), 0, 12000),
    (({'format_id': 'legacy', 'settled_ntd': 18000},), 0, 12000),
    (({'format_id': 'taishin', 'settled_ntd': 12000},), 18000, 0),
    (({'format_id': 'sinopac', 'settled_ntd': 18000}, {'format_id': 'taishin', 'settled_ntd': 12000}), 0, 0),
    (({'format_id': None, 'settled_ntd': 100},), None, None),
])
def test_funding_projection_uses_settlement_links_by_bank_including_fee_and_reopen(paid, client_remaining, subsidy_remaining):
    from infrastructure.mysql.staff_payout_repository import query_staff_funding_portions
    class Cursor(_Cursor):
        def __init__(self):
            super().__init__()
            self.responses = iter((
                ({'funding_kind': 'client', 'amount_ntd': 18000, 'due_date': date(2026, 10, 15)},
                 {'funding_kind': 'subsidy', 'amount_ntd': 12000, 'due_date': date(2026, 10, 15)}), paid))
        def fetchall(self):
            return next(self.responses)
    cursor = Cursor()
    portions = query_staff_funding_portions(cursor, 'obligation:1', lock=True)
    assert {p.funding_kind: p.remaining_ntd for p in portions} == {'client': client_remaining, 'subsidy': subsidy_remaining}
    assert 'FOR UPDATE' in cursor.calls[0][0]
    assert 'reversal_of_event_id' in cursor.calls[1][0]


@pytest.mark.parametrize('bank,occurred_on,memo,subsidy_due,expected,error', [
    ('sinopac', date(2026, 10, 15), None, date(2026, 10, 15), 18000, None),
    ('taishin', date(2026, 10, 15), '合成月嫂甲', date(2026, 10, 15), 12000, None),
    ('taishin', date(2026, 11, 15), '合成月嫂甲 HC115807', date(2026, 10, 15), 12000, None),
    ('taishin', date(2026, 11, 15), '合成月嫂甲', date(2026, 10, 15), None, 'outgoing_staff_payout_month_no_match'),
    ('taishin', date(2026, 10, 15), '合成月嫂甲 HC115808', date(2026, 10, 15), None, 'staff_memo_case_mismatch'),
    ('taishin', date(2026, 11, 15), '合成月嫂甲', None, 12000, None),
    ('taishin', date(2026, 10, 15), '合成月嫂甲', date(2026, 10, 15), None, 'subsidy_direct_arrangement_active'),
])
def test_owner_load_checks_taishin_memo_case_and_month_and_limits_each_bank_installment(
    monkeypatch, bank, occurred_on, memo, subsidy_due, expected, error,
):
    from types import SimpleNamespace
    from domains.finance_import.statement_archive import ArrangementEvent, CaseArrangement
    from infrastructure.mysql.accounting_workspace_repository import MySqlAccountingWorkspaceState
    from subsystems.staff_payables.case_accounting_query import StaffFundingPortion
    import infrastructure.mysql.manual_supplement_evidence as evidence
    import infrastructure.mysql.staff_payout_repository as module

    case_no = '115000007'

    class Cursor(_BankReadCursor):
        def execute(self, statement, params=()):
            if 'FROM order_lifecycle_state_events' in statement:
                self.rows = []
            elif 'FROM client_legacy_virtual_accounts mapping' in statement:
                mapping = {'99781699115807': case_no, '99781699115808': '115000008'}
                self.rows = [{'case_no': mapping[params[0]]}]
            else:
                super().execute(statement, params)

    cursor = Cursor({})
    repository = MySqlStaffPayoutRepository(object())

    def read_arrangement(state, selected_case, *, for_update=False):
        assert selected_case == case_no and for_update
        if error == 'subsidy_direct_arrangement_active':
            return CaseArrangement(case_no, 1, (
                ArrangementEvent(1, 'confirm_direct', '政府直付', 'synthetic', '2026-10-15T00:00:00+00:00'),
            ))
        return CaseArrangement(case_no)

    monkeypatch.setattr(MySqlAccountingWorkspaceState, 'arrangement', read_arrangement)
    monkeypatch.setattr(cursor, 'fetchone', lambda: None, raising=False)
    selection = SimpleNamespace(event_type=StaffPayoutEventType.PAYOUT, difference_mode=None, obligation_identities=('obligation:1',))
    monkeypatch.setattr(evidence, 'manual_source_matches', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(module, '_load_bank_accounts', lambda *_: ())
    monkeypatch.setattr(module, '_load_obligation_events', lambda *_: ())
    monkeypatch.setattr(module, '_obligation_facts', lambda *_: (StaffPayableFacts('obligation:1', 7, MoneyNTD(30000)),))
    monkeypatch.setattr(module, '_load_blocking_anomalies', lambda *_: {})
    monkeypatch.setattr(repository, '_outgoing_bank_facts', lambda *_: ())
    monkeypatch.setattr(repository, '_reopen_fact', lambda *_: None)
    monkeypatch.setattr(module, '_bank_facts_version', lambda *_: 1)
    monkeypatch.setattr(module, 'query_staff_funding_portions', lambda *_args, **_kwargs: (
        StaffFundingPortion('client', 18000, date(2026, 10, 15), 0, 18000),
        StaffFundingPortion('subsidy', 12000, subsidy_due, 0, 12000)))
    def qualified_split(_cursor, _banks, roots, _obligations, _lock):
        from domains.payroll.installments import PayrollInstallment
        from subsystems.staff_payables.payout_reconciliation import StaffSubsidySplit
        if not roots[0]['has_installments']:
            raise ValueError('staff_installment_funding_unconfirmed')
        return StaffSubsidySplit(case_no,'obligation:1',1,True,30000,12000,18000,12000,False,
            (PayrollInstallment('client',18000,date(2026,10,15)),
             PayrollInstallment('subsidy',12000,subsidy_due)))
    monkeypatch.setattr(repository, '_prepare_subsidy_split', qualified_split)
    source = {'transaction_date': occurred_on, 'currency': 'TWD', 'format_id': bank, 'memo': memo}
    obligation = {'obligation_identity': 'obligation:1', 'case_no': case_no, 'has_installments': True}
    if error:
        with pytest.raises(ValueError, match=error):
            repository._assemble_facts(cursor, selection, 7, 1, (source,), (obligation,), True)
        return
    facts = repository._assemble_facts(cursor, selection, 7, 1, (source,), (obligation,), True)
    assert facts.obligations[0].installment_limit == MoneyNTD(expected)
    with pytest.raises(ValueError, match='staff_installment_funding_unconfirmed'):
        repository._assemble_facts(cursor, selection, 7, 1, (source,),
            ({**obligation, 'has_installments': False, 'requires_funding_split': True},), True)


def test_query_due_date_follows_unpaid_funding_when_subsidy_was_paid_first(monkeypatch):
    import infrastructure.mysql.staff_payout_repository as module
    from subsystems.staff_payables.case_accounting_query import StaffFundingPortion
    class Cursor(_Cursor):
        def fetchall(self):
            return ({'obligation_identity': 'obligation:1', 'has_installments': True, 'due_date': date(2026, 10, 15),
                'net_paid_ntd': 12000, 'amount_due_ntd': 30000},)
    monkeypatch.setattr(module, 'query_staff_funding_portions', lambda *_args, **_kwargs: (
        StaffFundingPortion('client', 18000, date(2026, 11, 15), 0, 18000),
        StaffFundingPortion('subsidy', 12000, date(2026, 10, 15), 12000, 0)))
    assert module._query_obligation_rows(Cursor(), 7)[0]['due_date'] == '2026-11-15'


class _Connection:
    def __init__(self) -> None:
        self.cursor_value = _Cursor()

    def cursor(self):
        return self.cursor_value


class _BankReadCursor(_Cursor):
    def __init__(self, source, account_owner=7):
        super().__init__()
        self.source = source
        self.account_owner = account_owner
        self.rows = []

    def execute(self, statement, params=()):
        super().execute(statement, params)
        if 'FROM finance_import_rows fir' in statement:
            self.rows = [self.source]
        elif 'FROM staff_bank_accounts' in statement:
            self.rows = ([{'account_no': '000012345678', 'staff_id': self.account_owner, 'is_primary': 1}]
                         if '000012345678' in params else [])
        elif 'FROM staff WHERE' in statement:
            self.rows = [{'id': 7, 'name': '合成月嫂甲'}, {'id': 8, 'name': '合成月嫂乙'}]
        else:
            raise AssertionError('Unexpected bank projection query')

    def fetchall(self):
        return self.rows


def _candidate_from_bank_source(source, account_owner=7):
    cursor = _BankReadCursor(source, account_owner)
    selection = StaffPayoutSelection(StaffPayoutEventType.PAYOUT, ('33',), ('obligation:1',))
    rows = _load_selected_bank_rows(cursor, selection, False)
    rows = _verify_taishin_memo_recipients(cursor, rows, False)
    accounts = _load_bank_accounts(cursor, rows, False)
    return build_staff_payout_candidate(
        (_outgoing_bank_fact(rows[0], 7, ()),),
        (StaffPayableFacts('obligation:1', 7, MoneyNTD(500)),),
        bank_accounts=accounts, require_primary_account_owner=True,
    )


def _sinopac_bank_source():
    return {'id': 33, 'format_id': 'sinopac', 'resolved_counterparty_account': '115807',
            'bank_references': {'交易參考編號': '000012345678', '備註': 'HC115807服務人員'},
            'transaction_date': date(2026, 11, 3), 'debit': 500, 'credit': None,
            'direction': 'outgoing', 'currency': 'TWD', 'classification_type': 'staff_payout',
            'reconciliation_status': 'pending', 'payout_event_id': None,
            'dedup_fingerprint': 'c' * 64}


def test_sinopac_case_suffix_is_not_used_as_staff_recipient_bank_account():
    source = _sinopac_bank_source()
    candidate = _candidate_from_bank_source(source)

    assert candidate.resulting_status is StaffPayableStatus.COMPLETED
    assert source['resolved_counterparty_account'] == '115807'
    assert source['bank_references']['交易參考編號'] == '000012345678'


def test_sinopac_payout_does_not_check_the_reference_against_staff_accounts():
    candidate = _candidate_from_bank_source(_sinopac_bank_source(), account_owner=8)
    assert candidate.resulting_status is StaffPayableStatus.COMPLETED


@pytest.mark.parametrize('format_id', ['sinopac', 'legacy'])
def test_sinopac_payout_accepts_selected_obligation_without_recipient_account(format_id):
    source = _sinopac_bank_source()
    source['format_id'] = format_id
    source['bank_references'] = {'備註': 'HC115807服務人員'}
    candidate = _candidate_from_bank_source(source)
    assert candidate.resulting_status is StaffPayableStatus.COMPLETED


@pytest.mark.parametrize('memo,error', [
    ('合成月嫂甲 HC115807', None),
    ('合成月嫂乙', 'cross_staff_allocation_forbidden'),
    ('HC115807', 'staff_memo_recipient_unconfirmed'),
])
def test_taishin_payout_verifies_only_original_memo_name_without_bank_account(memo, error):
    source = {**_sinopac_bank_source(), 'format_id': 'taishin', 'memo': memo,
              'resolved_counterparty_account': None, 'bank_references': {}}
    if error:
        with pytest.raises(ValueError, match=error):
            _candidate_from_bank_source(source)
    else:
        assert _candidate_from_bank_source(source).resulting_status is StaffPayableStatus.COMPLETED
    assert source['resolved_counterparty_account'] is None


def _candidate(
    source_identity: str,
    *,
    source_identities: tuple[str, ...] | None = None,
) -> StaffPayoutCandidate:
    event = StaffPayoutLedgerEventCandidate(
        "payout-event:1",
        StaffPayoutEventType.PAYOUT,
        StaffPayoutEventStatus.SUCCEEDED,
        7,
        MoneyNTD(1_100),
        finance_import_fact_identity=source_identity,
    )
    recovery = StaffOverpaymentRecoveryCandidate(
        "staff-overpayment-recovery:1",
        7,
        MoneyNTD(100),
        source_identities or (source_identity,),
        ("obligation:1",),
    )
    return StaffPayoutCandidate(
        7,
        MoneyNTD(1_100),
        MoneyNTD(1_000),
        (),
        PreviewFingerprint("a" * 64),
        (event,),
        (),
        StaffPayableStatus.RECOVERY_REQUIRED,
        StaffPayoutDifferenceMode.OVERPAYMENT,
        recovery,
    )


def _repository() -> tuple[MySqlStaffPayoutRepository, _Connection]:
    connection = _Connection()
    repository = MySqlStaffPayoutRepository(connection)
    repository._event_ids["payout-event:1"] = 101
    repository.bind_apply_request(
        StaffPayoutApplyRequest(
            StaffPayoutSelection(
                StaffPayoutEventType.PAYOUT,
                ("11",),
                ("obligation:1",),
                difference_mode=StaffPayoutDifferenceMode.OVERPAYMENT,
            ),
            ExpectedVersion(0),
            ExpectedVersion(0),
            PreviewFingerprint("b" * 64),
            IdempotencyKey("recovery-write"),
            ActorContext("operator"),
            "record overpayment",
            CorrelationId("recovery-write"),
        )
    )
    return repository, connection


def test_recovery_producer_persists_canonical_finance_import_row_identity() -> None:
    repository, connection = _repository()

    repository.append_overpayment_recovery(_candidate("11"))

    recovery_params = connection.cursor_value.calls[0][1]
    assert recovery_params[4] == '["finance-import-row:11"]'


def test_recovery_producer_accepts_existing_canonical_identity() -> None:
    repository, connection = _repository()

    repository.append_overpayment_recovery(_candidate("finance-import-row:11"))

    assert connection.cursor_value.calls[0][1][4] == '["finance-import-row:11"]'


@pytest.mark.parametrize("source_identity", ("0", "-1", "bank:11", "finance-import-row:0"))
def test_recovery_producer_fails_closed_for_non_positive_or_invalid_identity(
    source_identity: str,
) -> None:
    repository, connection = _repository()

    with pytest.raises(ValueError, match="staff_overpayment_recovery_source_bank_fact_invalid"):
        repository.append_overpayment_recovery(_candidate(source_identity))

    assert connection.cursor_value.calls == []


def test_recovery_producer_fails_closed_when_canonicalization_creates_duplicates() -> None:
    repository, connection = _repository()

    with pytest.raises(ValueError, match="staff_overpayment_recovery_source_bank_fact_invalid"):
        repository.append_overpayment_recovery(
            _candidate(
                "11",
                source_identities=("11", "finance-import-row:11"),
            )
        )

    assert connection.cursor_value.calls == []


def test_bank_facts_version_is_safe_across_the_json_javascript_boundary() -> None:
    row = {
        "id": 4,
        "dedup_fingerprint": "f" * 64,
        "transaction_date": "2026-08-15",
        "debit": 12_000,
        "credit": 0,
        "direction": "outgoing",
        "currency": "TWD",
        "resolved_counterparty_account": "masked-account",
        "classification_type": "staff_payout",
        "reconciliation_status": "unmatched",
        "payout_event_id": None,
    }

    version = _bank_facts_version((row,), None)

    assert 0 <= version <= (2**53) - 1


def test_sinopac_full_payout_succeeds_without_installments_even_when_requires_funding_split(monkeypatch):
    from datetime import date
    from types import SimpleNamespace
    import infrastructure.mysql.staff_payout_repository as module
    import infrastructure.mysql.manual_supplement_evidence as evidence
    from domains.staff_payables.reconciliation import StaffPayableFacts
    from shared_kernel.money import MoneyNTD
    from subsystems.staff_payables.payout_reconciliation import StaffPayoutEventType

    repository = module.MySqlStaffPayoutRepository(_Connection())
    cursor = _Cursor()
    monkeypatch.setattr(cursor, 'fetchone', lambda: None, raising=False)
    monkeypatch.setattr(evidence, 'manual_source_matches', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(module, '_load_bank_accounts', lambda *_: ())
    monkeypatch.setattr(module, '_load_obligation_events', lambda *_: ())
    monkeypatch.setattr(module, '_obligation_facts', lambda *_: (StaffPayableFacts('obligation:60k', 7, MoneyNTD(60000)),))
    monkeypatch.setattr(module, '_load_blocking_anomalies', lambda *_: {})
    monkeypatch.setattr(repository, '_outgoing_bank_facts', lambda *_: ())
    monkeypatch.setattr(repository, '_reopen_fact', lambda *_: None)
    monkeypatch.setattr(module, '_bank_facts_version', lambda *_: 1)
    monkeypatch.setattr(module, '_funding_settlements', lambda *_args, **_kwargs: ({'client': 0, 'subsidy': 0}, False))

    selection = SimpleNamespace(event_type=StaffPayoutEventType.PAYOUT, difference_mode=None, obligation_identities=('obligation:60k',))
    obligation = {'obligation_identity': 'obligation:60k', 'case_no': 'CASE-60K', 'has_installments': False, 'requires_funding_split': True, 'funding_not_held': 1}

    # 足額 60,000（或含 15 元手續費 59,985）永豐出款可正常核銷
    for debit in (60000, 59985):
        source = {'transaction_date': date(2026, 12, 1), 'currency': 'TWD', 'format_id': 'sinopac', 'memo': '', 'debit': debit}
        facts = repository._assemble_facts(cursor, selection, 7, 1, (source,), (obligation,), True)
        assert facts.obligations[0].obligation_identity == 'obligation:60k'
        assert facts.obligations[0].installment_limit is None

    # 未足額的部分永豐出款 (24,000) 在 requires_funding_split 下仍須阻擋
    partial_source = {'transaction_date': date(2026, 12, 1), 'currency': 'TWD', 'format_id': 'sinopac', 'memo': '', 'debit': 24000}
    with pytest.raises(ValueError, match='staff_installment_funding_unconfirmed'):
        repository._assemble_facts(cursor, selection, 7, 1, (partial_source,), (obligation,), True)

    # 已有 P台 補助出款時仍須阻擋
    monkeypatch.setattr(module, '_funding_settlements', lambda *_args, **_kwargs: ({'client': 0, 'subsidy': 12000}, False))
    full_source = {'transaction_date': date(2026, 12, 1), 'currency': 'TWD', 'format_id': 'sinopac', 'memo': '', 'debit': 60000}
    with pytest.raises(ValueError, match='staff_installment_funding_unconfirmed'):
        repository._assemble_facts(cursor, selection, 7, 1, (full_source,), (obligation,), True)
