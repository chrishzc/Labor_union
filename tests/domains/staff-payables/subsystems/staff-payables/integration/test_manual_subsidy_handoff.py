"""HANDOFF-A02..07: manual precedence, exact remaining balances and item-local blockers."""
from dataclasses import replace
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from domains.finance_import.statement_archive import ReconciledSubsidyEvidence
from domains.staff_payables.subsidy_handoff import SubsidyHandoffFacts, decide_subsidy_handoff
from domains.staff_payables.reconciliation import StaffPayableStatus
from infrastructure.mysql.accounts_payable_export_sources import (
    MySqlClientRefundExportSource, MySqlStaffPayableExportSource, _staff_fact, _staff_payment_route,
)
from subsystems.staff_payables.accounts_payable_export import (
    AccountsPayableExportWorkflow, ArchivedWorkbook, aggregate_accounts_payable_rows,
)
from subsystems.staff_payables.cash_requirements_query import (
    CashRefundFact, CashRequirementCase, query_cash_requirements,
)


def handoff(**changes):
    return decide_subsidy_handoff(replace(SubsidyHandoffFacts(
        'advance', 'unknown', False, '訂單完成', 30000, 12000, 30000,
        30000, 0, 0, 0, 0, False), **changes))


def staff_row(portion='subsidy', **changes):
    return dict(obligation_identity='staff:case:1', case_no='CASE', staff_id=1,
        recipient_name='測試月嫂', amount_due_ntd=30000, export_amount_ntd=12000,
        due_date=date(2026, 11, 15), payout_status='partially_paid', primary_account_count=1,
        bank_code='0040000', account_no='000001', installment_funding=portion, **changes)


@pytest.mark.parametrize('automatic', ['unknown', 'waiting', 'split', 'direct'])
def test_last_manual_choice_wins_over_unknown_different_or_conflicted_automatic_result_without_government_cash(automatic):
    result = handoff(historical_scheme=automatic, historical_conflict=True)
    assert result.scheme == 'advance' and result.client_subsidy_reason is None


def test_old_direct_arrangement_never_fills_an_unsaved_new_plan_and_historical_case_keeps_its_original_scheme():
    pending = handoff(manual_scheme=None, historical_scheme='direct')
    assert pending.scheme == 'unknown' and '尚未正式確認' in pending.client_subsidy_reason
    old = handoff(manual_scheme=None, historical_scheme='advance', order_status='歷史訂單－服務完成')
    assert old.scheme == 'advance' and not old.manual and not old.confirmation_required


def test_early_manual_choice_blocks_only_subsidy_portion_until_formal_service_end():
    decision = handoff(manual_scheme='split', order_status='服務中', customer_amount_ntd=18000)
    subsidy = _staff_fact(_staff_payment_route(staff_row(), decision))
    normal = _staff_fact(_staff_payment_route(staff_row('client'), decision))
    assert subsidy.status is StaffPayableStatus.ANOMALY
    assert normal.status is StaffPayableStatus.PARTIALLY_PAID and normal.outgoing_bank == '31'


def test_split_routes_only_formal_remaining_subsidy_within_total_and_never_pays_subsidy_again_after_staff_received_total():
    decision = handoff(manual_scheme='split', customer_amount_ntd=18000, customer_paid_ntd=18000, staff_paid_ntd=18000)
    remaining = _staff_fact(_staff_payment_route(staff_row(), decision))
    assert remaining.amount.amount == 12000 and remaining.outgoing_bank == '633'
    assert 18000 + sum(item.amount.amount for item in aggregate_accounts_payable_rows((remaining,), ())) == 30000
    exhausted = _staff_fact(_staff_payment_route(staff_row(), handoff(manual_scheme='split', staff_paid_ntd=30000)))
    assert exhausted.status is StaffPayableStatus.ANOMALY
    assert aggregate_accounts_payable_rows((exhausted,), ()) == ()


@pytest.mark.parametrize('paid, blocked', [(18000, False), (18001, True)])
def test_corrected_split_self_pay_never_bypasses_customer_cash_cap(paid, blocked):
    decision = handoff(manual_scheme='split', corrected_split_self_pay_ntd=18000,
                       customer_amount_ntd=20000, customer_paid_ntd=paid)

    expected = '客戶期款或實收款金額與分別入款安排不符，請由原帳務流程核對。' if blocked else None
    assert decision.staff_subsidy_reason == expected


@pytest.mark.parametrize('paid', [None, 0, 18000])
def test_advance_choice_without_real_customer_advance_cannot_authorize_a_refund(paid):
    assert '墊款依據不足' in handoff(customer_paid_ntd=paid).client_subsidy_reason


def _corrected_advance(**changes):
    defaults = dict(total_ntd=24000, customer_amount_ntd=24000, customer_paid_ntd=26400,
        bank_candidate=True, has_customer_subsidy_payable=True, saved_advance=True,
        open_subsidy_return_count=1, open_subsidy_return_total_ntd=12000,
        open_subsidy_return_remaining_ntd=12000, open_subsidy_return_paid_ntd=0,
        correction_refund_ntd=2400)
    return handoff(**(defaults | changes))


@pytest.mark.parametrize('stage_nominal', [24000, None])
def test_established_advance_obligation_survives_correction_explained_by_general_refund(stage_nominal):
    assert _corrected_advance(customer_amount_ntd=stage_nominal).client_subsidy_reason is None


@pytest.mark.parametrize('changes', [
    dict(open_subsidy_return_count=0, open_subsidy_return_total_ntd=None,
        open_subsidy_return_remaining_ntd=None),
    dict(open_subsidy_return_count=2),
    dict(open_subsidy_return_total_ntd=11000, open_subsidy_return_remaining_ntd=11000),
    dict(open_subsidy_return_total_ntd=15000),
    dict(open_subsidy_return_remaining_ntd=6000, open_subsidy_return_paid_ntd=6000),
    dict(saved_advance=False),
    dict(customer_amount_ntd=None, saved_advance=False),
    dict(correction_refund_ntd=None),
    dict(customer_amount_ntd=None, correction_refund_ntd=None),
    dict(correction_refund_ntd=2300),
    dict(open_subsidy_return_paid_ntd=6000),
    dict(customer_evidence_ambiguous=True),
    dict(customer_paid_ntd=None),
    dict(customer_paid_ntd=25400),
    dict(customer_amount_ntd=26400),
    dict(bank_candidate=False),
])
def test_corrected_advance_without_complete_evidence_still_blocks(changes):
    assert '墊款依據不足' in _corrected_advance(**changes).client_subsidy_reason


@pytest.mark.parametrize('status', ['訂單完成', '歷史訂單－服務完成'])
def test_bank_confirmed_scheme_hands_off_to_the_original_cash_and_export_queries(status):
    advance = handoff(order_status=status, confirmation_source='bank')
    assert advance.confirmed and not advance.manual and advance.client_subsidy_reason is None
    rows = cash_rows(cash_case(confirmed_subsidy_plan=advance.confirmed,
        confirmed_scheme=advance.scheme, confirmation_required=advance.confirmation_required,
        subsidy_refund_reason=advance.client_subsidy_reason))
    assert len(rows) == 1 and rows[0].unpaid_amount_ntd == 12000
    assert not any('尚未正式確認' in reason for reason in rows[0].pending_reasons)
    split = handoff(order_status=status, confirmation_source='bank', manual_scheme='split',
        customer_amount_ntd=18000, customer_paid_ntd=18000, staff_paid_ntd=18000)
    payable = _staff_fact(_staff_payment_route(staff_row(), split))
    assert split.confirmed and not split.manual and payable.outgoing_bank == '633'
    assert payable.amount.amount == 12000 and payable.status is StaffPayableStatus.PARTIALLY_PAID


def test_split_existing_customer_subsidy_refund_is_a_local_conflict_not_a_reassignment():
    decision = handoff(manual_scheme='split', has_customer_subsidy_payable=True)
    affected = _staff_payment_route(staff_row(), decision)
    normal = _staff_payment_route(staff_row('client'), decision)
    assert '既有客戶補助退款矛盾' in affected['funding_reason']
    assert normal['payout_status'] == 'partially_paid' and normal['due_date'] == date(2026, 11, 15)


class Cursor:
    def __init__(self, rows): self.rows, self.statements = rows, []
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def execute(self, sql, parameters):
        assert sql.lstrip().startswith('SELECT')
        self.statements.append((sql, parameters))
    def fetchall(self): return self.rows


class Connection:
    def __init__(self, rows): self.reader = Cursor(rows)
    def cursor(self): return self.reader


@pytest.mark.parametrize('scheme,payable', [('advance', True), ('split', False), ('direct', False)])
def test_existing_refund_uses_manual_purpose_and_remains_read_only_with_its_formed_date_and_balance(scheme, payable):
    rows = ({'obligation_identity':'refund:1', 'case_no':'CASE', 'obligation_type':'subsidy_return',
        'recipient_name':'測試客戶', 'amount_due_ntd':8000, 'net_refunded_ntd':4000,
        'due_date':date(2026, 10, 15), 'refund_bank_code':'0040000', 'refund_account_no':'000001'},
        {'obligation_identity':'normal:1', 'case_no':'CASE', 'obligation_type':'refund',
        'recipient_name':'測試客戶', 'amount_due_ntd':500, 'net_refunded_ntd':0,
        'due_date':date(2026, 10, 15), 'refund_bank_code':'0040000', 'refund_account_no':'000001'})
    original = tuple(dict(row) for row in rows)
    connection = Connection(rows)
    facts = MySqlClientRefundExportSource(connection, case_query=lambda _: handoff(manual_scheme=scheme)).load(date(2026,11,15))
    assert facts[0].payable is payable and facts[0].amount.amount == 8000
    assert facts[0].payment_date == date(2026,10,15) and facts[1].payable
    assert rows == original
    exported = aggregate_accounts_payable_rows((), facts)
    assert sum(item.amount.amount for item in exported) == 8500 if payable else sum(item.amount.amount for item in exported) == 500


def cash_case(**changes):
    return replace(CashRequirementCase('CASE','測試客戶','訂單完成',True,date(2026,10,31),
        '一般市民',None,None,None,True,False,(),(), subsidy_ntd=12000,
        confirmation_required=True, service_completed=True), **changes)


def cash_rows(case):
    return query_cash_requirements(SimpleNamespace(query_cases=lambda *_:(case,))).rows


def test_missing_manual_plan_and_missing_formal_refund_remain_pending_without_fabricating_payee_or_payable():
    missing = cash_rows(cash_case())
    assert len(missing) == 1 and missing[0].recipient_name is None
    assert missing[0].unpaid_amount_ntd is None and '尚未正式確認' in missing[0].pending_reasons[0]
    after_choice = cash_rows(cash_case(confirmed_subsidy_plan=True, confirmed_scheme='advance'))
    assert after_choice[0].certainty == 'estimated'
    assert '尚未建立正式補助退款應付' in ' '.join(after_choice[0].pending_reasons)
    assert cash_rows(cash_case(confirmed_subsidy_plan=True, confirmed_scheme='direct')) == ()
    assert cash_rows(cash_case(service_completed=False)) == ()


def test_confirmed_refund_conflict_remains_visible_while_normal_refund_is_unaffected():
    case = cash_case(confirmed_subsidy_plan=True, confirmed_scheme='direct', has_subsidy_return=True,
        subsidy_refund_reason='既有補助退款與人工安排不符', refunds=(
            CashRefundFact('subsidy','client_subsidy_return',8000,date(2026,10,15),'客戶',True),
            CashRefundFact('normal','client_refund',500,date(2026,10,15),'客戶',True)))
    rows = cash_rows(case)
    assert rows[0].pending_reasons == ('既有補助退款與人工安排不符',)
    assert rows[1].pending_reasons == ()
    assert [item.unpaid_amount_ntd for item in rows] == [8000,500]


def test_manual_plan_cannot_convert_a_full_subsidy_obligation_into_customer_advance_or_extra_salary():
    decision=handoff(manual_scheme='advance',total_ntd=12000,subsidy_ntd=12000,
        customer_amount_ntd=0,customer_paid_ntd=0)
    assert '免自備' in decision.staff_subsidy_reason and '免自備' in decision.client_subsidy_reason
    assert _staff_fact(_staff_payment_route(staff_row(),decision)).status is StaffPayableStatus.ANOMALY


@pytest.mark.parametrize('changes', [dict(full_subsidy_order=True),dict(funding_conflict=True)])
def test_manual_selection_cannot_mask_a_formal_full_subsidy_or_amount_source_conflict(changes):
    decision=handoff(**changes)
    assert decision.staff_subsidy_reason is not None and decision.client_subsidy_reason is not None
    ordinary=_staff_fact(_staff_payment_route(staff_row('client'),decision))
    assert ordinary.status is (StaffPayableStatus.ANOMALY if decision.full_subsidy else StaffPayableStatus.PARTIALLY_PAID)


def test_handoff_keeps_an_excess_formal_refund_pending_instead_of_silently_exporting_the_old_amount():
    from domains.staff_payables.subsidy_handoff import subsidy_refund_amount_reason
    assert subsidy_refund_amount_reason(12000,8000,4000) is None
    rows=cash_rows(cash_case(confirmed_subsidy_plan=True,confirmed_scheme='advance',has_subsidy_return=True,
        refunds=(CashRefundFact('excess','client_subsidy_return',13000,date(2026,10,15),'客戶',True),)))
    assert rows[0].unpaid_amount_ntd==13000 and '超出本案補助' in rows[0].pending_reasons[0]
    assert handoff(manual_scheme='split',staff_subsidy_paid_ntd=13000).staff_subsidy_reason
    assert handoff(manual_scheme='split',full_subsidy_order=True,customer_amount_ntd=0,
        customer_paid_ntd=0,total_ntd=12000,subsidy_ntd=0).staff_subsidy_reason


@pytest.mark.parametrize('scheme',['advance','direct','split'])
def test_a_manual_choice_does_not_convert_incompatible_formed_customer_charges_or_receipts(scheme):
    if scheme=='split':
        result=handoff(manual_scheme=scheme,customer_amount_ntd=30000,customer_paid_ntd=30000)
        assert '分別入款安排不符' in result.staff_subsidy_reason
    else:
        result=handoff(manual_scheme=scheme,customer_amount_ntd=18000,customer_paid_ntd=18000)
        assert result.client_subsidy_reason is not None


@pytest.mark.parametrize('scheme',['unknown','waiting','advance'])
def test_historical_formal_refund_without_a_new_plan_keeps_its_original_legal_source_eligibility(scheme):
    result=handoff(manual_scheme=None,historical_scheme=scheme,order_status='歷史訂單－服務完成')
    assert not result.confirmation_required and result.client_subsidy_reason is None


def test_historical_source_conflict_is_not_relaxed_by_the_new_manual_handoff():
    result=handoff(manual_scheme=None,historical_scheme='unknown',historical_conflict=True,order_status='歷史訂單－服務完成')
    assert _staff_fact(_staff_payment_route(staff_row('client'),result)).status is StaffPayableStatus.ANOMALY


def full_handoff(**changes):
    facts = dict(manual_scheme='split', total_ntd=30000, subsidy_ntd=30000,
        customer_amount_ntd=0, customer_paid_ntd=0, staff_paid_ntd=18000,
        staff_subsidy_paid_ntd=18000, full_subsidy_order=True)
    facts.update(changes)
    return handoff(**facts)


@pytest.mark.parametrize('government_paid', [None, 0])
@pytest.mark.parametrize('customer_paid', [None, 0])
def test_formal_full_subsidy_with_split_needs_no_customer_cash_receipt_to_export_remaining_payable(
    government_paid, customer_paid,
):
    decision = full_handoff(government_received_ntd=government_paid, customer_paid_ntd=customer_paid)

    assert decision.scheme == 'split' and decision.full_subsidy
    assert decision.manual and decision.confirmation_required
    assert decision.staff_subsidy_reason is None
    assert decision.client_subsidy_reason is not None
    rows = aggregate_accounts_payable_rows((_staff_fact(_staff_payment_route(staff_row(), decision)),), ())
    assert len(rows) == 1 and rows[0].outgoing_bank == '633'
    assert rows[0].amount.amount == 12000
    assert 18000 + rows[0].amount.amount == 30000
    assert cash_rows(cash_case(confirmed_scheme=decision.scheme, subsidy_ntd=decision.subsidy_ntd,
        confirmed_subsidy_plan=decision.confirmed, confirmation_required=decision.confirmation_required,
        subsidy_refund_reason=decision.client_subsidy_reason)) == ()


@pytest.mark.parametrize('changes', [
    dict(full_subsidy_order=False, manual_scheme=None), dict(total_ntd=None), dict(subsidy_ntd=None),
    dict(customer_amount_ntd=None), dict(total_ntd=0, subsidy_ntd=0),
    dict(subsidy_ntd=12000), dict(customer_amount_ntd=1), dict(customer_paid_ntd=1),
    dict(funding_conflict=True), dict(historical_conflict=True), dict(order_status='服務中'),
    dict(staff_paid_ntd=30000), dict(staff_subsidy_paid_ntd=30001),
    dict(has_customer_subsidy_payable=True), dict(customer_subsidy_paid_ntd=1),
])
def test_confirmed_full_subsidy_keeps_missing_conflicting_or_exhausted_sources_blocked(changes):
    decision = full_handoff(**changes)
    fact = _staff_fact(_staff_payment_route(staff_row(), decision))

    assert decision.staff_subsidy_reason is not None
    if changes.get('full_subsidy_order') is not False:
        assert '尚未正式確認' not in decision.staff_subsidy_reason
    assert fact.status is StaffPayableStatus.ANOMALY
    assert aggregate_accounts_payable_rows((fact,), ()) == ()


@pytest.mark.parametrize("scheme", [None, "advance", "direct"])
def test_full_subsidy_requires_split_confirmation_before_exporting_staff_payment(scheme):
    decision = full_handoff(manual_scheme=scheme, staff_paid_ntd=0, staff_subsidy_paid_ntd=0)
    fact = _staff_fact(_staff_payment_route(staff_row(), decision))
    assert decision.staff_subsidy_reason is not None
    assert fact.status is StaffPayableStatus.ANOMALY
    assert aggregate_accounts_payable_rows((fact,), ()) == ()


@pytest.mark.parametrize('paid', [0, 18000, 30000])
def test_full_subsidy_handoff_and_original_readers_feed_the_same_list_and_excel_without_financial_writes(
    monkeypatch, paid,
):
    from infrastructure.mysql import accounting_workspace_repository as workspace_repository

    target_date = date(2026, 11, 15)
    case = SimpleNamespace(
        funding=SimpleNamespace(full_subsidy=True, total_ntd=30000),
        staff_receivable_ntd=30000, subsidy_ntd=30000, customer_amount_ntd=0,
        scheme_case_total_ntd=None, reconciled_subsidy_evidence=ReconciledSubsidyEvidence(),
        full_subsidy=True, full_subsidy_eligibility=True, arrangement=None,
        subsidy_plan=None, scheme='split', scheme_conflict=False,
        cash_by_flow={'C': 0, 'G': 0, 'PS': 0, 'PT': paid, 'RS': 0, 'RT': 0},
        staff_items=(SimpleNamespace(direction='payable', summary_included=True, actual_ntd=paid),),
    )
    full_row = {**staff_row(), 'export_amount_ntd': 30000 - paid,
                'funding_root_total':30000, 'funding_settled_total':paid,
                'payout_status': 'partially_paid' if paid else 'payable'}
    ordinary = {**staff_row('client'), 'obligation_identity': 'staff:other:1', 'case_no': 'OTHER',
                'staff_id': 2, 'recipient_name': '一般月嫂', 'amount_due_ntd': 5000,
                'export_amount_ntd': 5000, 'payout_status': 'payable'}
    ordinary.update(funding_root_total=5000,funding_settled_total=0)
    staff_rows = (ordinary,) if paid == 30000 else (full_row, ordinary)
    refunds = ({'obligation_identity': 'normal:1', 'case_no': 'CASE', 'obligation_type': 'refund',
        'recipient_name': '一般退款', 'amount_due_ntd': 500, 'net_refunded_ntd': 0,
        'due_date': target_date, 'refund_bank_code': '0040000', 'refund_account_no': '000001'},)
    before = deepcopy((case, staff_rows, refunds))

    class ReadOnlyCursor(Cursor):
        def execute(self, sql, parameters):
            super().execute(sql, parameters)
            if 'AS has_customer_subsidy_payable' in sql:
                self.rows = ({'status': '訂單完成', 'has_customer_subsidy_payable': 0},)
            elif 'FROM client_obligations' in sql:
                self.rows = refunds
            else:
                self.rows = staff_rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    connection = SimpleNamespace(reader=ReadOnlyCursor(()))
    connection.cursor = lambda: connection.reader
    def workspace(actual, *, include_staff_availability=True):
        assert actual is connection
        assert include_staff_availability is False
        return SimpleNamespace(query=lambda case_no: case)

    monkeypatch.setattr(workspace_repository, 'build_accounting_workspace', workspace)
    from subsystems.staff_payables.case_accounting_query import StaffFundingPortion
    monkeypatch.setattr('infrastructure.mysql.staff_payout_repository.query_staff_funding_portions',
        lambda cursor, identity, **kwargs: (
            StaffFundingPortion('subsidy',30000,target_date,paid,30000-paid),) if identity=='staff:case:1'
            else (StaffFundingPortion('client',5000,target_date,0,5000),))

    def case_query(case_no):
        if case_no == 'OTHER':
            return handoff()
        return workspace_repository.query_subsidy_payable_handoff(connection, case_no)

    archived = []

    def save(year, filename, content, digest):
        archived.append(content)
        return ArchivedWorkbook(filename, digest)

    workflow = AccountsPayableExportWorkflow(
        MySqlStaffPayableExportSource(connection, case_query=case_query),
        MySqlClientRefundExportSource(connection, case_query=case_query),
        SimpleNamespace(save=save), nullcontext,
        lambda: datetime(2026, 11, 1, tzinfo=timezone.utc),
    )
    listed = workflow.query(target_date)
    receipt = workflow.export(target_date)
    sheet = load_workbook(BytesIO(receipt.workbook_bytes)).active
    exported = tuple(sheet.iter_rows(min_row=3, values_only=True))

    full_rows = [row for row in listed if row.outgoing_bank == '633']
    assert len(full_rows) == int(paid < 30000)
    assert paid + sum(row.amount.amount for row in full_rows) == 30000
    assert sorted(row.amount.amount for row in listed if row.outgoing_bank == '31') == [500, 5000]
    assert receipt.row_count == len(listed) == len(exported)
    assert sorted((row[1], row[5]) for row in exported) == sorted(
        ('台新銀行' if row.outgoing_bank == '633' else '永豐銀行', row.amount.amount) for row in listed)
    assert archived == [receipt.workbook_bytes]
    assert (case, staff_rows, refunds) == before


@pytest.mark.parametrize("received,subsidy,formal_total,scheme,source_conflict,payroll_candidate_total", [
    pytest.param(True, 5000, None, 'unknown', False, 12000, id='receipt-without-formal-case-total'),
    pytest.param(False, 5000, None, 'unknown', False, 12000, id='subsidy-without-formal-receipt'),
    pytest.param(True, None, None, 'unknown', False, 12000, id='receipt-without-formal-subsidy'),
    pytest.param(True, 5000, 12000, 'unknown', False, 12000, id='matching-money-without-scheme'),
    pytest.param(True, 5000, 12000, 'split', False, 12000, id='formal-split'),
    pytest.param(True, 5000, 12000, 'split', False, 13000, id='formal-split-payroll-mismatch'),
    pytest.param(True, 5000, 13000, 'unknown', True, 12000, id='conflicting-formal-sources'),
    pytest.param(True, 0, 13000, 'unknown', True, 12000, id='conflict-with-zero-subsidy'),
])
def test_historical_handoff_reads_formal_scheme_before_first_payable(
    monkeypatch, received, subsidy, formal_total, scheme, source_conflict, payroll_candidate_total,
):
    from infrastructure.mysql import accounting_workspace_repository as workspace_repository

    case = SimpleNamespace(
        funding=SimpleNamespace(total_ntd=formal_total, full_subsidy=False) if formal_total is not None else None,
        staff_receivable_ntd=None, subsidy_ntd=subsidy, customer_amount_ntd=7000,
        scheme_case_total_ntd=formal_total,
        reconciled_subsidy_evidence=ReconciledSubsidyEvidence(
            receipts=(('finance-import-row:1', 7000),) if received else (),
        ),
        full_subsidy=False, full_subsidy_eligibility=False,
        subsidy_plan=SimpleNamespace(confirmation_source='bank') if scheme == 'split' else None,
        scheme=scheme, scheme_conflict=source_conflict, arrangement=None,
        cash_by_flow=None, staff_items=(),
    )

    class OrderCursor(Cursor):
        def execute(self, sql, parameters):
            assert sql.startswith("SELECT")

        def fetchone(self):
            return {'status': '歷史訂單－服務完成', 'has_customer_subsidy_payable': False}

    connection = SimpleNamespace(cursor=lambda: OrderCursor(()))
    monkeypatch.setattr(workspace_repository, 'build_accounting_workspace',
        lambda _, *, include_staff_availability=True: SimpleNamespace(query=lambda case_no: case))

    current = workspace_repository.query_subsidy_payable_handoff(connection, 'CASE')
    candidate = workspace_repository.query_subsidy_payable_handoff(
        connection, 'CASE', payroll_candidate_total=payroll_candidate_total,
    )

    assert current.scheme == candidate.scheme == scheme
    assert current.confirmed == candidate.confirmed == (scheme == 'split')
    if source_conflict:
        reason = '歷史補助方案或金額來源互相衝突，請由原帳務流程核對。'
        assert current.staff_subsidy_reason == candidate.staff_subsidy_reason == reason
    elif scheme == 'split' and payroll_candidate_total != formal_total:
        assert current.staff_subsidy_reason is None
        assert candidate.staff_subsidy_reason == '正式客戶計價與月嫂應收來源互相矛盾，請由原帳務流程核對。'
    else:
        assert current.staff_subsidy_reason is None and candidate.staff_subsidy_reason is None


def test_established_unserved_order_is_treated_as_completed_for_subsidy_handoff() -> None:
    decision = handoff(order_status='成立後未服務')

    assert decision.client_subsidy_reason is None
    assert decision.staff_subsidy_reason is None


def test_split_allows_uncredited_customer_gross_amount_when_paid_within_self_pay() -> None:
    allowed = handoff(
        manual_scheme='split',
        total_ntd=36000,
        subsidy_ntd=12000,
        customer_amount_ntd=36000,
        customer_paid_ntd=24000,
        staff_paid_ntd=24000,
        bank_candidate=False,
    )
    assert allowed.staff_subsidy_reason is None

    overpaid = handoff(
        manual_scheme='split',
        total_ntd=36000,
        subsidy_ntd=12000,
        customer_amount_ntd=36000,
        customer_paid_ntd=36000,
        staff_paid_ntd=0,
        bank_candidate=False,
    )
    assert overpaid.staff_subsidy_reason == '客戶期款或實收款金額與分別入款安排不符，請由原帳務流程核對。'


@pytest.mark.parametrize("status,stage,complete,nominal,refund,overage,untouched,allowed", [
    ("訂單完成", "scheme", True, 26400, 2400, None, False, True),
    ("訂單完成", "scheme", True, 26400, None, None, False, False),
    ("訂單完成", "scheme", True, 26400, 2300, None, False, False),
    ("訂單完成", "scheme", True, 26500, 2400, None, False, False),
    ("訂單完成", "second", False, 26400, 2400, None, False, False),
    ("訂單完成", "first", True, 26400, 2400, None, False, False),
    ("訂單取消", "scheme", True, 26400, 2400, None, False, False),
    ("訂單完成", "scheme", True, 26400, None, 2400, True, True),
    ("訂單完成", "scheme", True, 24000, None, 2400, True, True),
    ("訂單完成", "scheme", True, 26400, None, 2400, False, False),
    ("訂單完成", "scheme", True, 26400, None, 2399, True, False),
    ("訂單完成", "scheme", True, None, None, 2400, True, False),
    ("訂單完成", "second", False, 24000, None, 2400, True, False),
    ("訂單取消", "scheme", True, 26400, None, 2400, True, False),
])
def test_completed_advance_bank_handoff_keeps_closed_stage_nominal_separate_from_net_billing(
    monkeypatch, status, stage, complete, nominal, refund, overage, untouched, allowed,
):
    from domains.finance_import.statement_archive import CollectionProgress
    from infrastructure.mysql import accounting_workspace_repository as workspace

    case = SimpleNamespace(
        scheme="advance", historical_stages=False, scheme_conflict=False,
        funding=SimpleNamespace(total_ntd=24000), scheme_case_total_ntd=24000,
        staff_receivable_ntd=None, subsidy_ntd=12000, customer_amount_ntd=nominal,
        reconciled_subsidy_evidence=ReconciledSubsidyEvidence(receipts=(("finance-import-row:1", 26400),)),
        full_subsidy=False, full_subsidy_eligibility=False, arrangement=None,
        subsidy_plan=SimpleNamespace(confirmation_source="bank", selected_scheme="advance"),
        cash_by_flow=None, staff_items=(), full_subsidy_client_cash=None,
        collection_progress=CollectionProgress(stage, complete),
    )

    class OrderCursor(Cursor):
        def execute(self, sql, parameters):
            assert sql.startswith("SELECT")

        def fetchone(self):
            return {"status": status, "has_customer_subsidy_payable": True}

    monkeypatch.setattr(workspace, "build_accounting_workspace",
                        lambda *_args, **_kwargs: SimpleNamespace(query=lambda _: case))
    monkeypatch.setattr(workspace, "_load_existing_advance_correction",
                        lambda *_: (1, 12000, 12000, 0, refund))
    monkeypatch.setattr(workspace, "_has_untouched_advance_subsidy_liability",
                        lambda _connection, case_no, amount: untouched if (case_no, amount) == ("CASE", 12000) else False)
    monkeypatch.setattr(workspace, "_proven_advance_refunds", lambda *_: (0, overage))
    decision = workspace.query_subsidy_payable_handoff(
        SimpleNamespace(cursor=lambda: OrderCursor(())), "CASE",
        proposed_scheme="advance", bank_candidate=True,
    )
    assert (decision.client_subsidy_reason is None) is allowed
    assert case.customer_amount_ntd == nominal


@pytest.mark.parametrize("proof,case_fields,expected", [
    (500, {}, True),
    (None, {}, False),
    (499, {}, False),
    (500, {"customer_amount_ntd": None}, False),
    (500, {"customer_evidence_ambiguous": True}, False),
    (500, {"order_status": "訂單取消"}, False),
    (500, {"bank_candidate": True}, False),
])
def test_completed_manual_advance_requires_exact_overage_refund_evidence(proof, case_fields, expected):
    case = dict(total_ntd=24000, customer_amount_ntd=24000, customer_paid_ntd=24500,
                proven_general_refund_ntd=proof)
    assert (handoff(**(case | case_fields)).client_subsidy_reason is None) is expected


@pytest.mark.parametrize("state,remaining,paid,reversed,expected", [
    ("open", 500, 0, 0, 500),
    ("open", 100, 400, 0, 500),
    ("open", 180, 400, 80, 500),
    ("settled", 0, 500, 0, 500),
    ("open", 80, 400, 0, 0),
    ("cancelled", 100, 400, 0, 0),
])
def test_overage_refund_evidence_is_same_case_remaining_plus_net_paid(state, remaining, paid, reversed, expected):
    import sqlite3

    from infrastructure.mysql.accounting_workspace_repository import _proven_overage_refund_ntd

    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE client_obligations (case_no TEXT, obligation_identity TEXT, amount_due_ntd INTEGER,
                status TEXT, obligation_type TEXT, direction TEXT, source_obligation_identity TEXT);
            CREATE TABLE client_ledger_entries (id INTEGER, case_no TEXT, entry_type TEXT, reversal_of_entry_id INTEGER);
            CREATE TABLE client_receipt_overage_dispositions (case_no TEXT, refund_obligation_identity TEXT,
                overage_amount_ntd INTEGER, receipt_ledger_entry_id INTEGER, receivable_obligation_identity TEXT);
            CREATE TABLE client_ledger_obligation_allocations (obligation_identity TEXT, ledger_entry_id INTEGER, amount_ntd INTEGER);
            INSERT INTO client_receipt_overage_dispositions VALUES ('SYN-A','R-A',500,1,'stage-A'),
                ('SYN-B','R-B',100,4,'stage-B'), ('SYN-A','R-cross',100,4,'stage-A');
            INSERT INTO client_ledger_entries VALUES (1,'SYN-A','receipt',NULL),(2,'SYN-A','refund',NULL),
                (3,'SYN-A','refund_reversal',2),(4,'SYN-B','receipt',NULL),(5,'SYN-B','refund',NULL);
            INSERT INTO client_obligations VALUES ('SYN-B','R-B',100,'open','refund','payable_to_client','stage-B'),
                ('SYN-A','R-cross',100,'open','refund','payable_to_client','stage-A');
            INSERT INTO client_ledger_obligation_allocations VALUES ('R-A',5,9999);
        """)
        db.execute("INSERT INTO client_obligations VALUES ('SYN-A','R-A',?,?, 'refund','payable_to_client','stage-A')",
                   (remaining, state))
        db.executemany("INSERT INTO client_ledger_obligation_allocations VALUES ('R-A',?,?)",
                       [(2, paid), (3, reversed)])

        class Cursor:
            def execute(self, sql, params):
                self.rows = db.execute(sql.replace("%s", "?"), params)

            def fetchall(self):
                return self.rows.fetchall()

        assert _proven_overage_refund_ntd(SimpleNamespace(cursor=lambda: nullcontext(Cursor())), "SYN-A") == expected


@pytest.mark.parametrize("gross,proof,with_second_placeholder,display,lookups", [
    (19200, 16800, True, 19200, 1),
    (19200, 12000, True, None, 1),
    (19200, 36001, True, None, 1),
    (36000, 16800, True, None, 0),
    (None, 16800, True, None, 0),
    (19200, 16800, False, None, 0),
])
def test_net_customer_amount_requires_current_total_and_exact_formal_correction(
    gross, proof, with_second_placeholder, display, lookups,
):
    from domains.client_finance.obligation_planning import PaymentStage
    from subsystems.finance_import.accounting_workspace import (
        AccountingWorkspace, ClientAccountingItem, ClientCasePaymentTerms,
    )

    class State:
        def case_client(self, case_no):
            return "合成客戶"

        def dismissed(self, case_no, **_kwargs):
            return {}

    items = tuple(ClientAccountingItem(
        f"fixture:{stage}", "receivable", stage, "fixture", amount, amount,
        True, "v1", None, settled=True, payment_stage=stage,
    ) for stage, amount in (("deposit", 12000), ("first", 24000)))
    calls = []

    def correction(case_no):
        calls.append(case_no)
        return proof

    terms = ClientCasePaymentTerms(
        zero_stages=(PaymentStage.SECOND,) if with_second_placeholder else (),
    )
    state = AccountingWorkspace(
        State(), lambda *_args, **_kwargs: (items, ()), lambda *_args, **_kwargs: ((), ()),
        payment_terms=lambda _: terms, case_total=lambda _: gross,
        proven_correction_refund=correction,
    ).query("SYN-NET")
    assert state.customer_amount_ntd == (36000 if with_second_placeholder else None)
    assert state.net_customer_amount_ntd == display
    assert calls == ["SYN-NET"] * lookups


@pytest.mark.parametrize("mutations,expected", [
    ((), True),
    (("UPDATE client_obligations SET amount_due_ntd=11999",), False),
    (("UPDATE client_obligation_events SET after_amount_ntd=11999",), False),
    (("UPDATE client_obligation_events SET case_no='SYN-B'",), False),
    (("UPDATE client_obligation_events SET event_type='adjusted'",), False),
    (("INSERT INTO client_obligations VALUES ('SYN-A','old-return',0,'cancelled','subsidy_return','payable_to_client',2)",), False),
    (("INSERT INTO client_obligation_events VALUES (2,'SYN-A','S-A','subsidy_return','payable_to_client','adjusted',12000,13000)",), False),
    (("INSERT INTO client_ledger_obligation_allocations VALUES ('S-A',100),('S-A',-100)",), False),
    (("INSERT INTO client_finance_noncash_events VALUES ('S-A')",), False),
    (("INSERT INTO finance_case_accounting_markers VALUES ('SYN-A')",), False),
    (("INSERT INTO finance_case_accounting_markers VALUES ('SYN-B')",), True),
])
def test_bank_overage_requires_the_original_untouched_subsidy_liability(mutations, expected):
    import sqlite3

    from infrastructure.mysql.accounting_workspace_repository import _has_untouched_advance_subsidy_liability

    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE client_obligations (case_no TEXT, obligation_identity TEXT, amount_due_ntd INTEGER,
                status TEXT, obligation_type TEXT, direction TEXT, current_event_id INTEGER);
            CREATE TABLE client_obligation_events (id INTEGER, case_no TEXT, obligation_identity TEXT,
                obligation_type TEXT,direction TEXT,event_type TEXT,before_amount_ntd INTEGER,after_amount_ntd INTEGER);
            CREATE TABLE client_ledger_obligation_allocations (obligation_identity TEXT, amount_ntd INTEGER);
            CREATE TABLE client_finance_noncash_events (target_identity TEXT);
            CREATE TABLE finance_case_accounting_markers (case_no TEXT);
            INSERT INTO client_obligations VALUES ('SYN-A','S-A',12000,'open','subsidy_return','payable_to_client',1),
                ('SYN-B','S-B',12000,'open','subsidy_return','payable_to_client',3);
            INSERT INTO client_obligation_events VALUES
                (1,'SYN-A','S-A','subsidy_return','payable_to_client','established',0,12000),
                (3,'SYN-B','S-B','subsidy_return','payable_to_client','established',0,12000);
        """)
        for mutation in mutations:
            db.execute(mutation)

        class Cursor:
            def execute(self, sql, params):
                self.rows = db.execute(sql.replace("%s", "?"), params)

            def fetchone(self):
                return self.rows.fetchone()

        connection = SimpleNamespace(cursor=lambda: nullcontext(Cursor()))
        assert _has_untouched_advance_subsidy_liability(connection, "SYN-A", 12000) is expected


@pytest.mark.parametrize("source_kind,expected_allowed", [
    ("amount_control_change", True),
    ("auto_completion_receipt", True),
    ("contract_completion_receipt", True),
    ("subsidy_plan_event", True),
    ("terms_receipt", True),
    ("unproven_manual_refund", False),
    ("missing_client_amount_event", False),
    ("cross_case_source_stage", False),
    ("client_receipt", True),
    ("client_receipt_without_formal_proof", False),
    ("late_service_end", True),
    ("late_service_end_wrong_bank_row", False),
    ("late_service_end_missing_cancellation_status", False),
    ("terms_wrong_establishment_hash", False),
    ("terms_with_unrelated_receipt_reversal", True),
    ("terms_with_valid_refund_reversal", True),
])
def test_115000071_isomorphic_formal_correction_and_overage_handoff(
    monkeypatch, source_kind, expected_allowed,
):
    from hashlib import sha256
    import json
    import sqlite3

    from domains.finance_import.statement_archive import CollectionProgress
    from infrastructure.mysql import accounting_workspace_repository as workspace

    case_no = "SYN-115000071"
    source_stage_id = f"client-obligation:{case_no}:first"
    op_key = "client-amount-correction-2026-12-16"
    if source_kind.startswith("client_receipt"):
        op_key = sha256(b"settlement-1").hexdigest()
    elif source_kind.startswith("late_service_end"):
        op_key = "late-service-end:1"
    if source_kind == "amount_control_change":
        corr_id = "client-correction:" + sha256(f"{source_stage_id}:{op_key}".encode()).hexdigest()
        event_key = "client-amount:" + sha256(f"{op_key}:{corr_id}".encode()).hexdigest()
    elif source_kind == "subsidy_plan_event":
        corr_id = "client-correction:" + sha256(f"{case_no}:subsidy-plan:{op_key}:merged-refund".encode()).hexdigest()
        event_key = "client-amount:" + sha256(f"subsidy-plan:{op_key}:{corr_id}".encode()).hexdigest()
    elif source_kind.startswith(("client_receipt", "late_service_end", "terms_")) or source_kind in {
        "auto_completion_receipt", "contract_completion_receipt",
    }:
        corr_id = "client-correction:" + sha256(f"{case_no}:{op_key}:merged-refund".encode()).hexdigest()
        event_key = "client-amount:" + sha256(f"{op_key}:{corr_id}".encode()).hexdigest()
    elif source_kind == "unproven_manual_refund":
        corr_id = "client-correction:" + sha256(b"arbitrary-unproven-manual-refund").hexdigest()
        event_key = "client-amount:" + sha256(b"arbitrary-event").hexdigest()
    elif source_kind == "missing_client_amount_event":
        corr_id = "client-correction:" + sha256(f"{source_stage_id}:{op_key}".encode()).hexdigest()
        event_key = "manual-other:12345"
    else:
        corr_id = "client-correction:" + sha256(f"client-obligation:OTHER-CASE:first:{op_key}".encode()).hexdigest()
        event_key = "client-amount:" + sha256(f"{op_key}:{corr_id}".encode()).hexdigest()

    if source_kind == "terms_wrong_establishment_hash":
        event_key = "client-amount:" + sha256(b"unrelated parent and child").hexdigest()

    overage_id = "refund:overage:syn-115000071"
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE orders (case_no TEXT, status TEXT);
            CREATE TABLE client_obligations (case_no TEXT, obligation_identity TEXT, amount_due_ntd INTEGER,
                status TEXT, obligation_type TEXT, direction TEXT, source_obligation_identity TEXT);
            CREATE TABLE client_obligation_events (id INTEGER, case_no TEXT, obligation_identity TEXT,
                obligation_type TEXT, direction TEXT, event_type TEXT, source_obligation_identity TEXT,
                before_amount_ntd INTEGER, after_amount_ntd INTEGER, idempotency_key TEXT);
            CREATE TABLE client_ledger_entries (id INTEGER, case_no TEXT, entry_type TEXT,
                reversal_of_entry_id INTEGER, reconciliation_reference TEXT, finance_import_row_id INTEGER);
            CREATE TABLE client_finance_apply_receipts (case_no TEXT, result_snapshot TEXT);
            CREATE TABLE client_ledger_obligation_allocations (obligation_identity TEXT,
                ledger_entry_id INTEGER, amount_ntd INTEGER);
            CREATE TABLE client_receipt_overage_dispositions (case_no TEXT, refund_obligation_identity TEXT,
                overage_amount_ntd INTEGER, receipt_ledger_entry_id INTEGER, receivable_obligation_identity TEXT);
            CREATE TABLE order_terms_apply_receipts (case_no TEXT, idempotency_key TEXT);
            CREATE TABLE order_auto_completion_apply_receipts (case_no TEXT, idempotency_key TEXT);
            CREATE TABLE order_contract_completion_apply_receipts (case_no TEXT, idempotency_key TEXT);
            CREATE TABLE finance_case_subsidy_plan_events (case_no TEXT, operation_key TEXT);
            CREATE TABLE client_finance_amount_controls (obligation_identity TEXT, case_no TEXT);
            CREATE TABLE client_finance_amount_changes (obligation_identity TEXT, operation_key TEXT);
        """)
        db.execute("INSERT INTO orders VALUES (?, '訂單完成')", (case_no,))
        db.execute(
            "INSERT INTO client_obligations VALUES (?, ?, 0, 'settled', 'first', 'receivable_from_client', NULL)",
            (case_no, source_stage_id),
        )
        db.execute(
            "INSERT INTO client_obligations VALUES ('OTHER-CASE', 'client-obligation:OTHER-CASE:first', 0, 'settled', 'first', 'receivable_from_client', NULL)"
        )
        db.execute(
            "INSERT INTO client_ledger_entries VALUES (1, ?, 'receipt', NULL, ?, 7)",
            (case_no, op_key if source_kind.startswith("client_receipt") else "receipt:1"),
        )
        db.execute(
            "INSERT INTO client_obligations VALUES (?, ?, 12000, 'open', 'refund', 'payable_to_client', ?)",
            (case_no, overage_id, source_stage_id),
        )
        db.execute(
            "INSERT INTO client_receipt_overage_dispositions VALUES (?, ?, 12000, 1, ?)",
            (case_no, overage_id, source_stage_id),
        )
        target_source = "client-obligation:OTHER-CASE:first" if source_kind == "cross_case_source_stage" else source_stage_id
        db.execute(
            "INSERT INTO client_obligations VALUES (?, ?, 16800, 'open', 'refund', 'payable_to_client', ?)",
            (case_no, corr_id, target_source),
        )
        db.execute(
            "INSERT INTO client_obligation_events VALUES (10, ?, ?, 'refund', 'payable_to_client', 'established', ?, 0, 16800, ?)",
            (case_no, corr_id, target_source, event_key),
        )
        if source_kind in {"amount_control_change", "missing_client_amount_event"}:
            db.execute("INSERT INTO client_finance_amount_controls VALUES (?, ?)", (source_stage_id, case_no))
            db.execute("INSERT INTO client_finance_amount_changes VALUES (?, ?)", (source_stage_id, op_key))
        elif source_kind == "cross_case_source_stage":
            db.execute("INSERT INTO client_finance_amount_controls VALUES (?, 'OTHER-CASE')", (target_source,))
            db.execute("INSERT INTO client_finance_amount_changes VALUES (?, ?)", (target_source, op_key))
        elif source_kind == "auto_completion_receipt":
            db.execute("INSERT INTO order_auto_completion_apply_receipts VALUES (?, ?)", (case_no, op_key))
        elif source_kind == "contract_completion_receipt":
            db.execute("INSERT INTO order_contract_completion_apply_receipts VALUES (?, ?)", (case_no, op_key))
        elif source_kind == "subsidy_plan_event":
            db.execute("INSERT INTO finance_case_subsidy_plan_events VALUES (?, ?)", (case_no, op_key))
        elif source_kind.startswith("terms_"):
            db.execute("INSERT INTO order_terms_apply_receipts VALUES (?, ?)", (case_no, op_key))
        elif source_kind == "client_receipt":
            db.execute("INSERT INTO client_finance_apply_receipts VALUES (?, ?)", (case_no, json.dumps({
                "case_no": case_no, "status": "overage", "settlement_identity": op_key,
            })))
        elif source_kind.startswith("late_service_end"):
            bank_row_id = 88 if source_kind == "late_service_end_wrong_bank_row" else 7
            db.execute("INSERT INTO client_finance_apply_receipts VALUES (?, ?)", (case_no, json.dumps({
                "late_service_end_receipt": {
                    "bank_row_id": bank_row_id, "ledger_entry_id": 1,
                    **({} if source_kind.endswith("missing_cancellation_status") else {"cancellation_event_id": None}),
                },
            })))

        if source_kind == "terms_with_unrelated_receipt_reversal":
            db.execute("INSERT INTO client_ledger_entries VALUES (2, ?, 'reversal', 1, 'ref:1', 8)", (case_no,))
            db.execute("INSERT INTO client_ledger_obligation_allocations VALUES (?, 2, 1000)", (corr_id,))
        elif source_kind == "terms_with_valid_refund_reversal":
            db.execute("INSERT INTO client_ledger_entries VALUES (2, ?, 'refund', NULL, 'refund:1', 8)", (case_no,))
            db.execute("INSERT INTO client_ledger_entries VALUES (3, ?, 'refund_reversal', 2, 'reverse:1', 9)", (case_no,))
            db.execute("INSERT INTO client_ledger_obligation_allocations VALUES (?, 2, 1000)", (corr_id,))
            db.execute("INSERT INTO client_ledger_obligation_allocations VALUES (?, 3, 1000)", (corr_id,))

        class SqliteCursor:
            def execute(self, sql, params=()):
                self.rows = db.execute(sql.replace("%s", "?").replace("%%", "%"), params)

            def fetchone(self):
                return self.rows.fetchone()

            def fetchall(self):
                return self.rows.fetchall()

        connection = SimpleNamespace(cursor=lambda: nullcontext(SqliteCursor()))
        case = SimpleNamespace(
            scheme="advance",
            historical_stages=False,
            scheme_conflict=False,
            funding=SimpleNamespace(total_ntd=19200),
            scheme_case_total_ntd=19200,
            staff_receivable_ntd=19200,
            subsidy_ntd=12000,
            customer_amount_ntd=36000,
            reconciled_subsidy_evidence=ReconciledSubsidyEvidence(
                receipts=(("finance-import-row:1", 48000),),
            ),
            full_subsidy=False,
            full_subsidy_eligibility=False,
            arrangement=None,
            subsidy_plan=SimpleNamespace(confirmation_source="manual", selected_scheme="advance"),
            cash_by_flow=None,
            staff_items=(),
            full_subsidy_client_cash=None,
            collection_progress=CollectionProgress("scheme", True),
        )
        monkeypatch.setattr(
            workspace,
            "build_accounting_workspace",
            lambda *_args, **_kwargs: SimpleNamespace(query=lambda _: case),
        )

        assert workspace._proven_correction_refund_ntd(connection, case_no) == (
            16800 if expected_allowed else None
        )
        decision = workspace.query_subsidy_payable_handoff(connection, case_no)
        assert (decision.client_subsidy_reason is None) is expected_allowed
