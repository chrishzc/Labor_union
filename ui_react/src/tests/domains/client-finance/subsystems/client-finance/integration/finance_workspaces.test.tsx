import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FinancePage } from '../../../../../../pages/FinancePage';
import { monthlyAccountingClient, OpenAccountingRefreshSchema, type AccountingRange, type MonthlyAccountingReport } from '../../../../../../api/finance_import/monthly_accounting_client';
import { accountingPricingClient } from '../../../../../../api/client_finance/accounting_pricing_client';
import { financeAccountingClient, type CaseAccounting } from '../../../../../../api/finance_import/finance_accounting_client';
import { financeImportQueryClient } from '../../../../../../api/finance_import/finance_import_query_client';
import type { FinanceBankTransaction } from '../../../../../../api/finance_import/finance_import_query_schemas';
import { cashRequirementsQueryClient } from '../../../../../../api/accounts_payable/cash_requirements_query_client';
import { staffPayoutRemediationClient } from '../../../../../../api/staff_payables/staff_payout_remediation_client';
import { subsidyPeriodClient, type SubsidyPeriod } from '../../../../../../api/government_subsidy/period_reconciliation_client';
import { subsidyAdvanceSettlementClient } from '../../../../../../api/client_finance/subsidy_advance_settlement_client';
import { differenceResolutionClient } from '../../../../../../api/client_finance/difference_resolution_client';
import { weeklyOperationsReportQueryClient } from '../../../../../../api/reports/weekly_operations_report_query_client';
import { transport } from '../../../../../../api/shared/transport';
import { WEEKLY_OPERATIONS_REPORT } from '../../../../../fixtures/reports/weekly_operations_report_contract_fixtures';
import { paymentOverdueReminderClient } from '../../../../../../api/line_order_groups/payment_overdue_reminder_client';
import { notifyCaseAccountingChanged } from '../../../../../../api/shared/case_accounting_changes';
import { ApiHttpError } from '../../../../../../api/shared/typed_errors';

const caseNo = 'CASE-RPT-001';
const now = new Date();
const month = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`;
const date = `${month}-15`;
type MonthRow = MonthlyAccountingReport['rows'][number];
type Item = MonthRow['items'][number];
type Bank = MonthRow['bank_facts'][number];

function item(case_no: string, direction: Item['direction'], expected_ntd: number, actual_ntd: number, remaining_ntd: number, noncash_ntd = 0) {
  return {
    case_no, direction, expected_ntd, actual_ntd, remaining_ntd, noncash_ntd,
    identity: `${case_no}:${direction}`, client_name: case_no, party: case_no,
    due_date: date, label: direction === 'payable' ? '月嫂薪資' : '第一期',
  } satisfies Item;
}

function bank(case_no: string, cash_flow: NonNullable<Bank['cash_flow']>, amount_ntd: number) {
  return {
    identity: `bank:${case_no}`, occurred_on: date, direction: ['C', 'G'].includes(cash_flow) ? 'in' : 'out',
    cases: [case_no], bank: cash_flow === 'G' ? 'taishin' : 'sinopac', cash_flow, amount_ntd,
  } satisfies Bank;
}

function report(range: AccountingRange, items: ReturnType<typeof item>[] = [], bank_facts: ReturnType<typeof bank>[] = [], undated_item_count = 0): MonthlyAccountingReport {
  const sum = (direction: Item['direction'], field: 'expected_ntd' | 'actual_ntd' | 'remaining_ntd' | 'noncash_ntd') =>
    items.filter(row => row.direction === direction).reduce((total, row) => total + row[field], 0);
  const cash = (direction: Bank['direction']) => bank_facts.filter(row => row.direction === direction).reduce((total, row) => total + row.amount_ntd, 0);
  return {
    ...range, as_of: date, excluded_cases: [], undated_item_count,
    prior_overdue_receivable_count: 0, prior_overdue_receivable_ntd: 0, earliest_prior_overdue_month: null,
    rows: [{
      month: range.start_month, items, bank_facts,
      expected_in_ntd: sum('receivable', 'expected_ntd'), received_ntd: sum('receivable', 'actual_ntd'),
      remaining_in_ntd: sum('receivable', 'remaining_ntd'), other_in_ntd: sum('receivable', 'noncash_ntd'),
      expected_out_ntd: sum('payable', 'expected_ntd'), paid_ntd: sum('payable', 'actual_ntd'),
      remaining_out_ntd: sum('payable', 'remaining_ntd'), other_out_ntd: sum('payable', 'noncash_ntd'),
      cash_in_ntd: cash('in'), cash_out_ntd: cash('out'),
    }],
  };
}

function detail(case_no: string, overrides: Partial<CaseAccounting> = {}): CaseAccounting {
  return {
    case_no, client_name: case_no, receivable_ntd: null, received_ntd: null, payable_ntd: null, paid_ntd: null,
    pending_warning_count: 0, client_items: [], staff_items: [], transactions: [], warnings: [], ...overrides,
  };
}

const governmentRow: FinanceBankTransaction = {
  row_id: 9, row_identity: 'finance-import-row:9', transaction_date: date, bank: 'taishin', direction: 'incoming',
  amount_ntd: 12000, classification_type: 'government_subsidy', status: 'pending', disposition: 'business_pending',
  reference: 'G-9', counterparty_name: '新竹市政府', cases: [], review_reason: null, available_actions: [],
};

function periodView(period: SubsidyPeriod) {
  return {
    period, version: 1, label: `${period.year} · ${period.unit} · ${period.index}`, lines: [],
    total_ntd: 12000, coverage: [], recorded_lines: [], changed_cases: [], blocked_cases: [], can_reconcile: true,
  };
}

beforeEach(() => {
  // Every external request in this suite is either replaced by a typed owner fixture or rejected locally.
  for (const method of ['get', 'post', 'put', 'patch', 'delete'] as const) {
    vi.spyOn(transport, method).mockRejectedValue(new Error('No network in finance workbench tests'));
  }
  vi.spyOn(monthlyAccountingClient, 'query').mockImplementation(async range => report(range));
  vi.spyOn(financeAccountingClient, 'query').mockImplementation(async case_no => detail(case_no));
  vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue({
    items: [], total_count: 0, unknown_timeline_count: 0, unresolved_accounting_count: 0, unresolved_accounting_case_nos: [], next_cursor: null,
  });
  vi.spyOn(financeImportQueryClient, 'listBankTransactions').mockResolvedValue({ items: [governmentRow], pending_count: 1, next_before_row_id: null });
  vi.spyOn(weeklyOperationsReportQueryClient, 'query').mockResolvedValue(WEEKLY_OPERATIONS_REPORT);
  vi.spyOn(subsidyPeriodClient, 'query').mockImplementation(async period => periodView(period));
});

afterEach(() => {
  cleanup();
  window.history.replaceState(null, '', window.location.pathname);
  vi.restoreAllMocks();
});

function openFinance(tab = 'monthly') {
  window.history.replaceState(null, '', `#finance?tab=${tab}`);
  return render(<FinancePage />);
}

async function monthDetails(direction: 'receivable' | 'payable' = 'payable') {
  fireEvent.click(await screen.findByRole('tab', { name: direction === 'payable' ? '應付明細（出）' : '未核銷收款（進）' }));
  return within(await screen.findByRole('tabpanel'));
}

async function expectMonthlyAmount(label: '待收餘額（未核銷）' | '待付餘額（未核銷）', amount: string) {
  await waitFor(() => expect(screen.getByText(label).parentElement).toHaveTextContent(amount));
}

async function openCase(scope: ReturnType<typeof within>, selected: string, label = selected) {
  if (label === selected) {
    const row = await scope.findByRole('row', { name: new RegExp(selected) });
    fireEvent.click(within(row).getByRole('button', { name: '查看案件' }));
  } else {
    fireEvent.click(await scope.findByRole('button', { name: label }));
  }
  return within(await screen.findByRole('dialog', { name: `案件帳務 · ${selected}` }));
}

async function openGovernment() {
  openFinance('bank');
  fireEvent.click(await screen.findByRole('button', { name: '核對交易 G-9' }));
  const drawer = within(await screen.findByRole('dialog', { name: '核對交易' }));
  return within(await drawer.findByRole('region', { name: '政府補助整期核銷' }));
}

it('reloads the original bank transaction after a version conflict, without applying a mutation', async () => {
  const query = vi.mocked(financeImportQueryClient.listBankTransactions);
  query.mockImplementation(async (filter) => {
    if (filter.row_id) throw Object.assign(new Error('stale'), { status: 409 });
    return { items: [governmentRow], pending_count: 1, next_before_row_id: null };
  });
  openFinance('bank');
  fireEvent.click(await screen.findByRole('button', { name: '核對交易 G-9' }));
  const drawer = within(await screen.findByRole('dialog', { name: '核對交易' }));
  const alert = await drawer.findByRole('alert');
  expect(alert).toHaveClass('inline-alert-row');
  query.mockResolvedValue({ items: [governmentRow], pending_count: 1, next_before_row_id: null });
  fireEvent.click(within(alert).getByRole('button', { name: '重新載入' }));
  await drawer.findByRole('region', { name: '政府補助整期核銷' });
  expect(query.mock.calls.filter(([filter]) => filter.row_id === governmentRow.row_id)).toHaveLength(2);
  expect(transport.post).not.toHaveBeenCalled();
});

function changeCategory(category: AccountingRange['category']) {
  fireEvent.change(screen.getByLabelText('案件類別'), { target: { value: category } });
}

function caseListFixture() {
  const selected = 'SYN-RETURN-001';
  const order = { case_no: selected, client_name: '合成返回客戶', order_status: '訂單成立', staff_name: '合成人員',
    identity_status: null, start_date: null, end_date: null, actual_start_date: null, actual_end_date: null,
    service_days: null, total_employer_self_pay_payable: null };
  let accountingReadFailed = false;
  vi.spyOn(paymentOverdueReminderClient, 'cases').mockResolvedValue([]);
  vi.spyOn(paymentOverdueReminderClient, 'case').mockResolvedValue([]);
  let accounting = detail(selected, {
    staff_receivable_ntd: 9000, case_total_ntd: 10000, ongoing_completed: false,
    collection_progress: { stage: 'deposit', sources_complete: true, expected_ntd: 5000,
      received_ntd: 1000, remaining_ntd: 4000, due_date: '2000-01-01' },
  });
  vi.mocked(financeAccountingClient.query).mockImplementation(async () => accounting);
  const readPage = vi.mocked(financeAccountingClient.queryCaseList).mockImplementation(async request => {
    const progress = accounting.collection_progress;
    const visible = !(request.sub_tab === 'ongoing' && accounting.ongoing_completed)
      && (!request.stage || (!accountingReadFailed && request.stage === progress?.stage));
    return {
      items: visible ? [{
        order, accounting_read_failed: accountingReadFailed,
        client_line_bound: false, client_line_name: null,
        accounting: !accountingReadFailed && progress ? {
          case_total_ntd: accounting.case_total_ntd ?? null, collection_progress: progress,
          ongoing_completed: accounting.ongoing_completed ?? false,
          accounting_pending_reasons: [], scheme_pending_reason: null,
          has_formal_obligations: false, historical_stages: false, full_subsidy: false, estimate_stage: null,
        } : null,
      }] : [],
      total_count: visible ? 1 : 0, unresolved_accounting_count: accountingReadFailed ? 1 : 0, unresolved_accounting_case_nos: [],
      unknown_timeline_count: 0, next_cursor: null,
    };
  });
  return { selected, readPage,
    update: (changes: Partial<CaseAccounting>) => { accounting = { ...accounting, ...changes }; },
    failListAccounting: () => { accountingReadFailed = true; },
  };
}

async function filteredCaseList() {
  openFinance('case-accounting');
  await waitFor(() => expect(screen.getByRole('button', { name: '查詢案件' })).toBeEnabled());
  fireEvent.change(screen.getByLabelText('搜尋案件或對象'), { target: { value: 'SYN-RETURN' } });
  fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
  await waitFor(() => expect(screen.getByRole('button', { name: '查詢案件' })).toBeEnabled());
  fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'deposit' } });
  await waitFor(() => expect(screen.getByRole('button', { name: '查詢案件' })).toBeEnabled());
  fireEvent.change(screen.getByLabelText('時效篩選'), { target: { value: 'action' } });
  await waitFor(() => expect(screen.getByRole('button', { name: '查詢案件' })).toBeEnabled());
  return within(screen.getByRole('region', { name: '進行中案件清單' }));
}

async function caseListDrawer(scope: ReturnType<typeof within>, selected: string) {
  fireEvent.click(scope.getByRole('button', { name: '查看案件' }));
  const drawer = within(await screen.findByRole('dialog', { name: `案件帳務 · ${selected}` }));
  await drawer.findByRole('heading', { name: `${selected} · ${selected}` });
  return drawer;
}

function expectCaseListFilters() {
  expect(screen.getByLabelText('搜尋案件或對象')).toHaveValue('SYN-RETURN');
  expect(screen.getByLabelText('目前階段')).toHaveValue('deposit');
  expect(screen.getByLabelText('時效篩選')).toHaveValue('action');
}

describe('current finance workspaces', () => {
  it('returns from the real case drawer with filters and rows intact without reloading the list', async () => {
    const fixture = caseListFixture();
    const list = await filteredCaseList();
    expect(list.getByRole('row', { name: /SYN-RETURN-001/ })).toHaveTextContent('NT$ 10,000');
    const before = fixture.readPage.mock.calls.length;
    const drawer = await caseListDrawer(list, fixture.selected);
    const accountingReads = vi.mocked(financeAccountingClient.query).mock.calls.length;
    fireEvent.click(drawer.getAllByRole('button', { name: '關閉案件' })[0]);
    await waitFor(() => expect(screen.queryByRole('dialog', { name: `案件帳務 · ${fixture.selected}` })).not.toBeInTheDocument());
    expectCaseListFilters();
    expect(list.getByRole('row', { name: /SYN-RETURN-001/ })).toHaveTextContent('NT$ 10,000');
    expect(fixture.readPage).toHaveBeenCalledTimes(before);
    expect(financeAccountingClient.query).toHaveBeenCalledTimes(accountingReads);
    expect(fixture.readPage).toHaveBeenLastCalledWith(expect.objectContaining({ query_text: 'SYN-RETURN' }), expect.anything());
  });

  it('refreshes owner changes while the real drawer is open and excludes a newly completed case on return', async () => {
    const fixture = caseListFixture();
    const list = await filteredCaseList();
    const drawer = await caseListDrawer(list, fixture.selected);
    fixture.update({ case_total_ntd: 22000 });
    act(() => notifyCaseAccountingChanged(fixture.selected));
    await waitFor(() => expect(list.getByRole('row', { name: /SYN-RETURN-001/ })).toHaveTextContent('NT$ 22,000'));
    fireEvent.click(drawer.getAllByRole('button', { name: '關閉案件' })[0]);
    expectCaseListFilters();
    expect(list.getByRole('row', { name: /SYN-RETURN-001/ })).not.toHaveTextContent('NT$ 10,000');
    const reopened = await caseListDrawer(list, fixture.selected);
    fixture.update({ ongoing_completed: true });
    act(() => notifyCaseAccountingChanged(fixture.selected));
    await waitFor(() => expect(list.queryByRole('row', { name: /SYN-RETURN-001/ })).not.toBeInTheDocument());
    fireEvent.click(reopened.getAllByRole('button', { name: '關閉案件' })[0]);
    expectCaseListFilters();
    expect(list.getByText('目前沒有符合條件的進行中案件。')).toBeVisible();
  });

  it('does not present the previous successful accounting after a denied refresh and drawer return', async () => {
    const fixture = caseListFixture();
    const list = await filteredCaseList();
    const drawer = await caseListDrawer(list, fixture.selected);
    vi.mocked(financeAccountingClient.query).mockRejectedValue(new ApiHttpError(403, 'FORBIDDEN', 'Synthetic denied'));
    fixture.failListAccounting();
    act(() => notifyCaseAccountingChanged(fixture.selected));
    await waitFor(() => expect(drawer.getByRole('alert')).toHaveTextContent('目前沒有查閱帳務的權限。'));
    fireEvent.click(drawer.getAllByRole('button', { name: '關閉案件' })[0]);
    expectCaseListFilters();
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'all' } });
    await waitFor(() => expect(screen.getByRole('button', { name: '查詢案件' })).toBeEnabled());
    const row = list.getByRole('row', { name: /SYN-RETURN-001/ });
    expect(row).toHaveTextContent('帳務待查核（點擊開啟）');
    expect(row).not.toHaveTextContent('未建帳');
    expect(row).not.toHaveTextContent('NT$ 10,000');
    expect(row).not.toHaveTextContent('待收 NT$ 4,000');
  });

  it('redirects the retired payment destination link to monthly accounting', async () => {
    openFinance('payment-destination');
    await screen.findByRole('heading', { name: '每月帳務' });
    await waitFor(() => expect(monthlyAccountingClient.query).toHaveBeenCalled());
    expect(screen.queryByRole('heading', { name: '工會／代收付帳戶' })).not.toBeInTheDocument();
  });

  it('applies the same case category to receipt and payable rows and totals', async () => {
    const citizen = [item(caseNo, 'receivable', 100, 0, 100)];
    const nonCitizen = [item('115000099', 'receivable', 500, 0, 500), item('115000099', 'payable', 700, 0, 700)];
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range,
      range.category === 'all' ? [...citizen, ...nonCitizen] : range.category === 'non_citizen' ? nonCitizen : citizen));
    openFinance();
    changeCategory('subsidy');
    await expectMonthlyAmount('待收餘額（未核銷）', 'NT$ 100');
    expect((await monthDetails('receivable')).getByRole('row', { name: new RegExp(caseNo) })).toBeVisible();
    expect(screen.queryByRole('row', { name: /115000099/ })).not.toBeInTheDocument();

    changeCategory('non_citizen');
    await expectMonthlyAmount('待收餘額（未核銷）', 'NT$ 500');
    await expectMonthlyAmount('待付餘額（未核銷）', 'NT$ 700');
    expect((await monthDetails('receivable')).getByRole('row', { name: /115000099/ })).toBeVisible();
    expect((await monthDetails()).getByRole('row', { name: /115000099/ })).toBeVisible();
    expect(screen.queryByRole('row', { name: new RegExp(caseNo) })).not.toBeInTheDocument();

    changeCategory('all');
    await expectMonthlyAmount('待收餘額（未核銷）', 'NT$ 600');
    await expectMonthlyAmount('待付餘額（未核銷）', 'NT$ 700');
    expect(monthlyAccountingClient.query).toHaveBeenLastCalledWith(expect.objectContaining({ category: 'all' }), expect.any(AbortSignal));
  });

  it('keeps an absent staff obligation distinct from a real unpaid or zero balance', async () => {
    const missing = 'HISTORICAL-MISSING';
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range, [
      item(missing, 'receivable', 3000, 0, 3000), item('UNPAID', 'payable', 4000, 0, 4000), item('PAID', 'payable', 5000, 5000, 0),
    ]));
    openFinance();
    const table = await monthDetails();
    expect(table.getByRole('row', { name: /UNPAID/ })).toHaveTextContent('NT$ 4,000');
    const paidCells = within(table.getByRole('row', { name: /^PAID/ })).getAllByRole('cell');
    expect(paidCells[5]).toHaveTextContent('NT$ 5,000');
    expect(paidCells[6]).toHaveTextContent('NT$ 0');
    const drawer = await openCase(await monthDetails('receivable'), missing);
    expect(await drawer.findByText(/尚未(?:產生|建立)月嫂應付明細/)).toBeVisible();
    expect(drawer.queryByText('出款已結清')).not.toBeInTheDocument();
  });

  it('requeries owner payment progress and excludes closed balances from outstanding totals', async () => {
    let paid = 24000;
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range, [
      item('HISTORICAL', 'payable', 24000, paid, 24000 - paid),
      item('PARTIAL', 'payable', 24000, 19000, 5000),
      item('SETTLED', 'payable', 24000, 0, 0, 24000),
    ]));
    openFinance();
    await expectMonthlyAmount('待付餘額（未核銷）', 'NT$ 5,000');
    const table = await monthDetails();
    for (const caseName of [/HISTORICAL/, /SETTLED/]) {
      const settledCells = within(table.getByRole('row', { name: caseName })).getAllByRole('cell');
      expect(settledCells[5]).toHaveTextContent('NT$ 24,000');
      expect(settledCells[6]).toHaveTextContent('NT$ 0');
    }

    paid = 0;
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));
    await expectMonthlyAmount('待付餘額（未核銷）', 'NT$ 29,000');
    const reopenedCells = within((await monthDetails()).getByRole('row', { name: /HISTORICAL/ })).getAllByRole('cell');
    expect(reopenedCells[5]).toHaveTextContent('NT$ 0');
    expect(reopenedCells[6]).toHaveTextContent('NT$ 24,000');
  });

  it('keeps an overpaid caregiver at zero payable and shows the discrepancy in the case drawer', async () => {
    const overpaid = item('HANDOVER', 'payable', 16800, 17500, 0);
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range, [overpaid]));
    vi.mocked(financeAccountingClient.query).mockResolvedValue(detail('HANDOVER', {
      staff_items: [{ ...overpaid, has_payment: true, version: '1' }],
    }));
    vi.spyOn(differenceResolutionClient, 'staff').mockResolvedValue({
      case_no: 'HANDOVER',
      items: [{
        identity: 'recovery:handover', staff_id: 22, party: overpaid.party, original_ntd: 700, remaining_ntd: 700,
        noncash_ntd: 0, version: 1, status: 'open', related_cases: ['HANDOVER'],
        source_obligation_identities: [overpaid.identity], has_source_cash_evidence: true,
      }],
      events: [],
    });
    openFinance('monthly&case_no=HANDOVER');
    await expectMonthlyAmount('待付餘額（未核銷）', 'NT$ 0');
    const overpaidCells = within((await monthDetails()).getByRole('row', { name: /HANDOVER/ })).getAllByRole('cell');
    expect(overpaidCells[5]).toHaveTextContent('NT$ 17,500');
    expect(overpaidCells[6]).toHaveTextContent('NT$ 0');
    const drawer = within(await screen.findByRole('dialog', { name: '案件帳務 · HANDOVER' }));
    expect(await drawer.findByText(/正式未解除追償 NT\$ 700/)).toBeVisible();
    expect(drawer.getByRole('button', { name: '核對追償' })).toBeVisible();
    expect(drawer.getByText('已核銷 NT$ 17,500')).toBeVisible();
  });

  it('preserves a historically paid receipt without inventing a canonical bank receipt', async () => {
    const historical = item('HISTORICAL-PAID', 'receivable', 5000, 5000, 0);
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range, [historical]));
    vi.mocked(financeAccountingClient.query).mockResolvedValue(detail('HISTORICAL-PAID', {
      client_items: [{ ...historical, payment_stage: 'first', has_payment: true, version: '4' }],
    }));
    openFinance('monthly&case_no=HISTORICAL-PAID');
    const table = await monthDetails('receivable');
    expect(table.queryByRole('row', { name: /HISTORICAL-PAID/ })).not.toBeInTheDocument();
    const drawer = within(await screen.findByRole('dialog', { name: '案件帳務 · HISTORICAL-PAID' }));
    expect(await drawer.findByText('已繳齊')).toBeVisible();
    expect(screen.queryByRole('tab', { name: '已核銷收付款' })).not.toBeInTheDocument();
  });

  it('keeps partial and full actual receipts separate from refunds and non-cash ledger entries', async () => {
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range, [
      item('PARTIAL', 'receivable', 6000, 1000, 5000),
      item('PAID', 'receivable', 6000, 6000, 0),
      item('ADJUSTMENT', 'receivable', 4000, 0, 0, 4000),
    ], [bank('PARTIAL', 'C', 1000), bank('PAID', 'C', 6000), bank('REFUND', 'RS', 500), bank('SUBSIDY_RETURN', 'RT', 700)]));
    openFinance();
    const table = await monthDetails('receivable');
    expect(table.getByRole('row', { name: /PARTIAL/ })).toHaveTextContent('NT$ 5,000');
    expect(within(table.getByRole('row', { name: /PARTIAL/ })).getAllByRole('cell')[5]).toHaveTextContent('NT$ 1,000');
    expect(table.queryByRole('row', { name: /^PAID|ADJUSTMENT|REVERSAL|SUBSIDY_ADVANCE|REFUND/ })).not.toBeInTheDocument();
    expect(screen.getByText('應收總計').parentElement).toHaveTextContent(/NT\$ 16,000.*已收 NT\$ 11,000/);
    await expectMonthlyAmount('待收餘額（未核銷）', 'NT$ 5,000');
  });

  it('queries month, quarter and year through the same government period owner', async () => {
    const drawer = await openGovernment();
    const unit = await drawer.findByLabelText('彙總單位');
    await waitFor(() => expect(subsidyPeriodClient.query).toHaveBeenLastCalledWith(expect.objectContaining({ unit: 'quarter' }), expect.any(AbortSignal)));
    for (const value of ['month', 'year']) {
      fireEvent.change(unit, { target: { value } });
      await waitFor(() => expect(subsidyPeriodClient.query).toHaveBeenLastCalledWith(expect.objectContaining({ unit: value, index: 1 }), expect.any(AbortSignal)));
    }
    expect(drawer.queryByText('核准金額')).not.toBeInTheDocument();
  });

  it('exposes current navigation and separates formal amounts from undated and estimated amounts', async () => {
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range,
      [item('FORMAL', 'payable', 12000, 0, 12000)], [], 1));
    const caseWorkspace = openFinance('case-accounting');
    const nav = within(screen.getByRole('navigation', { name: '帳務工作區' }));
    expect(nav.getAllByRole('button').map(button => button.textContent)).toEqual(['案件帳務', '銀行對帳', '政府補助清單', '每月帳務']);
    await screen.findByRole('region', { name: '進行中案件清單' });
    expect(monthlyAccountingClient.query).not.toHaveBeenCalled();
    caseWorkspace.unmount();

    openFinance('monthly');
    await expectMonthlyAmount('待付餘額（未核銷）', 'NT$ 12,000');
    expect(screen.queryByText(/尚未確定撥款日的待付項目/)).not.toBeInTheDocument();
    expect(screen.queryByText(/NT\$ 21,000/)).not.toBeInTheDocument();
  });

  it('lists only formal due obligations and leaves service and collection estimates out of confirmed totals', async () => {
    const estimate = {
      row_id: 'service-estimate', case_no: 'SERVICE', recipient_name: '服務待結束客戶',
      payment_type: 'client_subsidy_return', certainty: 'estimated', source: 'subsidy_estimate',
      payment_status: 'pending', source_amount_ntd: 9000, unpaid_amount_ntd: 9000,
      payment_date: null, date_is_estimate: false, pending_reasons: ['服務尚未完成'],
    } as const;
    const forecast = vi.spyOn(cashRequirementsQueryClient, 'queryAll').mockResolvedValue([
      { ...estimate, pending_reasons: [...estimate.pending_reasons] },
      { ...estimate, row_id: 'collection-estimate', case_no: 'OTHER', recipient_name: '收款待確認客戶', pending_reasons: ['客戶服務費尚未收齊'] },
    ]);
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range,
      [item('FORMAL', 'payable', 9000, 0, 9000)]));
    openFinance();
    await expectMonthlyAmount('待付餘額（未核銷）', 'NT$ 9,000');
    const table = await monthDetails();
    expect(table.getByRole('row', { name: /FORMAL/ })).toBeVisible();
    expect(table.queryByRole('row', { name: /SERVICE|OTHER|服務待結束|收款待確認/ })).not.toBeInTheDocument();
    expect(forecast).not.toHaveBeenCalled();
  });

  it('opens the same exact-case subsidy and refund facts from the report and monthly payable', async () => {
    vi.mocked(financeAccountingClient.query).mockResolvedValue(detail(caseNo, {
      subsidy_ntd: 12000, bank_facts: [bank(caseNo, 'G', 12000)],
      client_items: [{ ...item(caseNo, 'payable', 8000, 0, 8000), label: '一般退款', version: '1', has_payment: false }],
    }));
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => report(range, [item(caseNo, 'payable', 8000, 0, 8000)]));
    const recovery = vi.spyOn(subsidyAdvanceSettlementClient, 'apply');
    openFinance('government-list');
    const fromReport = await openCase(within(screen.getByRole('region', { name: '政府補助報表查詢工作區' })), caseNo, `開啟案件 ${caseNo}`);
    expect(await fromReport.findByText('本案補助 NT$ 12,000')).toBeVisible();
    expect(fromReport.queryByText('實撥 NT$ 12,000')).not.toBeInTheDocument();
    fireEvent.click(fromReport.getAllByRole('button', { name: '關閉案件' })[0]);
    fireEvent.click(screen.getByRole('button', { name: '每月帳務' }));
    const fromPayable = await openCase(await monthDetails(), caseNo);
    expect(await fromPayable.findByText('本案補助 NT$ 12,000')).toBeVisible();
    expect(fromPayable.queryByText('實撥 NT$ 12,000')).not.toBeInTheDocument();
    const refunds = within(fromPayable.getByRole('region', { name: '一般退款明細，可左右捲動' }));
    expect(refunds.getByRole('columnheader', { name: '預計退款日' })).toBeVisible();
    const refund = within(refunds.getByRole('row', { name: /一般退款/ }));
    expect(refund.getByText(date, { exact: true })).toBeVisible();
    expect(refund.getByText('待退 NT$ 8,000')).toBeVisible();
    expect(fromPayable.getByText('一般退款待結：', { exact: false })).toHaveTextContent('NT$ 8,000');
    expect(vi.mocked(financeAccountingClient.query).mock.calls.map(([selected]) => selected)).toEqual([caseNo, caseNo]);
    expect(recovery).not.toHaveBeenCalled();
  });

  it('opens the staff owner identified by the matched bank payable', async () => {
    const payable = item(caseNo, 'payable', 42000, 0, 42000);
    vi.mocked(financeAccountingClient.query).mockResolvedValue(detail(caseNo, {
      staff_items: [{ ...payable, party: '第二位人員', has_payment: false, version: '1' }],
    }));
    vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({
      items: [{
        ...governmentRow, bank: 'sinopac', direction: 'outgoing', classification_type: 'staff_payout',
        reference: 'P-9', cases: [caseNo], counterparty_name: '第二位人員',
        reconciliation_target: { case_no: caseNo, obligation_identities: [payable.identity], staff_id: 22 },
      }], pending_count: 1, next_before_row_id: null,
    });
    const query = vi.spyOn(staffPayoutRemediationClient, 'query').mockResolvedValue({
      staff_id: 22, staff_payables_version: 1, events: [],
      obligations: [{ obligation_identity: payable.identity, case_no: caseNo, due_date: date,
        amount_due_ntd: 42000, net_paid_ntd: 0, balance_ntd: 42000, payout_status: 'payable' }],
    });
    openFinance('bank');
    fireEvent.click(await screen.findByRole('button', { name: '核對交易 P-9' }));
    await waitFor(() => expect(query).toHaveBeenCalledWith(22, expect.anything()));
    expect(await screen.findByText(/餘額 NT\$ 42,000/)).toBeVisible();
    expect(query).not.toHaveBeenCalledWith(11, expect.anything());
  });

  it('uses the selected government service period without an application submission step', async () => {
    const drawer = await openGovernment();
    const year = await drawer.findByLabelText('年度');
    const selectedYear = now.getFullYear() - 1;
    fireEvent.change(year, { target: { value: String(selectedYear) } });
    fireEvent.change(drawer.getByLabelText('季度'), { target: { value: '4' } });
    expect(await drawer.findByText(`${selectedYear} · quarter · 4`)).toBeVisible();
    expect(subsidyPeriodClient.query).toHaveBeenLastCalledWith({ unit: 'quarter', year: selectedYear, index: 4 }, expect.any(AbortSignal));
    expect(drawer.queryByText('預計申請年月')).not.toBeInTheDocument();
    expect(drawer.queryByRole('button', { name: '送件' })).not.toBeInTheDocument();
  });

  it('retries the government period query without fabricating zero or performing recovery', async () => {
    vi.mocked(subsidyPeriodClient.query).mockRejectedValueOnce(new Error('lost reply')).mockImplementation(async period => ({
      ...periodView(period),
      coverage: [{ receipt_id: 9, period, label: '本期已入款', amount_ntd: 12000, recovered_advance_ntd: 12000 }],
    }));
    const difference = vi.spyOn(subsidyPeriodClient, 'difference');
    const recovery = vi.spyOn(subsidyAdvanceSettlementClient, 'apply');
    const drawer = await openGovernment();
    expect(await drawer.findByRole('alert')).toHaveTextContent('補助資料暫時無法取得');
    expect(drawer.queryByText('NT$ 0')).not.toBeInTheDocument();
    fireEvent.click(drawer.getByRole('button', { name: '重新整理補助' }));
    expect(await drawer.findByText(/首筆實收 NT\$ 12,000；代墊回收 NT\$ 12,000/)).toBeVisible();
    expect(subsidyPeriodClient.query).toHaveBeenCalledTimes(2);
    expect(difference).not.toHaveBeenCalled();
    expect(recovery).not.toHaveBeenCalled();
  });
});

function casePricing(case_no: string, rate: number) {
  return {
    case_no, revision: 1, source: 'policy' as const,
    terms: { identity_name: '一般市民', rule: 'citizen' as const, subsidy_hours: 40,
      client: { covered: rate, excess: rate }, payroll: { covered: rate, excess: rate } },
    impact: { covered_hours: 8, excess_hours: 0, case_total_amount: 19_200, union_income_amount: 0,
      client_amount: 19_200, staff_covered_amount: 19_200, staff_excess_amount: 0, staff_total_amount: 19_200,
      subsidy_amount: 0, subsidy_return_amount: 0 },
  };
}

describe('FLS-H02 · 重新整理未結清帳務', () => {
  it('reads latest accounting and pricing in an already open standard case drawer', async () => {
    const fixture = caseListFixture();
    const pricing = vi.spyOn(accountingPricingClient, 'queryCase')
      .mockResolvedValueOnce(casePricing(fixture.selected, 300)).mockResolvedValue(casePricing(fixture.selected, 450));
    vi.spyOn(monthlyAccountingClient, 'refreshOpenAccounting').mockImplementation(async () => {
      fixture.update({ client_name: '重算後合成客戶', case_total_ntd: 19_200 });
      return OpenAccountingRefreshSchema.parse({
        as_of: '2026-11-01T00:00:00Z', scanned_cases: 1, scanned_open_cases: 1,
        updated_cases: 1, skipped_root_or_settled_cases: 0, skipped_root_settled_cases: 0,
        updated_order_due_dates: 0, updated_staff_obligations: 0, updated_installments: 0, updated_refunds: 0,
        failed_cases: 0, rebalanced_installments: 0, synced_projections: 0, blocked_settlement_cases: [],
        recomputed_principal_cases: 1, created_subsidy_refunds: 1, retired_subsidy_installments: 1,
        created_subsidy_coverage_receipts: 2,
      });
    });
    const drawer = await caseListDrawer(await filteredCaseList(), fixture.selected);
    const parameters = within(drawer.getByLabelText('帳務計價依據與核心參數'));
    expect(parameters.getAllByText('$300').length).toBeGreaterThan(0);
    const reads = vi.mocked(financeAccountingClient.query).mock.calls.length;
    const priceReads = pricing.mock.calls.length;
    fireEvent.click(drawer.getByRole('button', { name: /重新整理未結清帳務/ }));

    expect(await screen.findByRole('heading', { name: `${fixture.selected} · 重算後合成客戶` })).toBeVisible();
    expect(financeAccountingClient.query).toHaveBeenCalledTimes(reads + 1);
    expect(financeAccountingClient.query).toHaveBeenLastCalledWith(fixture.selected, expect.any(AbortSignal));
    expect(pricing).toHaveBeenCalledTimes(priceReads + 1);
    expect(pricing).toHaveBeenLastCalledWith(fixture.selected);
    expect(parameters.getAllByText('$450').length).toBeGreaterThan(0);
    expect(drawer.getByText(/已重算 1 筆案件本金。已建立 1 筆補助退款。已清理 1 筆舊補助分期。已補記 2 筆補助抵充。/)).toBeVisible();
  });

  it('keeps the draft and defers rereading until pricing changes are reverted', async () => {
    const fixture = caseListFixture();
    vi.spyOn(accountingPricingClient, 'queryCase').mockResolvedValue(casePricing(fixture.selected, 300));
    vi.spyOn(monthlyAccountingClient, 'refreshOpenAccounting').mockImplementation(async () => {
      fixture.update({ client_name: '重新讀取後客戶' });
      return {
        as_of: '2026-11-01T00:00:00Z', scanned_cases: 1, scanned_open_cases: 1,
        updated_cases: 1, skipped_root_or_settled_cases: 0, skipped_root_settled_cases: 0,
        updated_order_due_dates: 0, updated_staff_obligations: 0, updated_installments: 0, updated_refunds: 0,
        failed_cases: 0, rebalanced_installments: 0, synced_projections: 0, blocked_settlement_cases: [],
      };
    });
    const drawer = await caseListDrawer(await filteredCaseList(), fixture.selected);
    fireEvent.click(drawer.getByRole('button', { name: '調整服務與計價參數' }));
    const hourlyRate = await drawer.findByRole('spinbutton', { name: '補助用盡後客戶時薪' });
    fireEvent.change(hourlyRate, { target: { value: '420' } });
    const reads = vi.mocked(financeAccountingClient.query).mock.calls.length;
    fireEvent.click(drawer.getByRole('button', { name: /重新整理未結清帳務/ }));

    expect(await drawer.findByText(/已掃描 1 筆，更新 1 筆/)).toBeVisible();
    expect(hourlyRate).toHaveValue(420);
    expect(financeAccountingClient.query).toHaveBeenCalledTimes(reads);

    fireEvent.change(hourlyRate, { target: { value: '300' } });
    expect(await drawer.findByRole('heading', { name: `${fixture.selected} · 重新讀取後客戶` })).toBeVisible();
    expect(financeAccountingClient.query).toHaveBeenCalledTimes(reads + 1);
  });

  it.each([0, 1])('separates manual review from %s actual refresh failures and lets staff expand or dismiss the result', async failedCases => {
    vi.spyOn(monthlyAccountingClient, 'refreshOpenAccounting').mockResolvedValue({
      as_of: '2026-11-01T00:00:00Z', scanned_cases: 6, scanned_open_cases: 4,
      updated_cases: 1, skipped_root_or_settled_cases: 2, skipped_root_settled_cases: 2,
      updated_order_due_dates: 0, updated_staff_obligations: 0, updated_installments: 0, updated_refunds: 0,
      failed_cases: failedCases, rebalanced_installments: 0, synced_projections: 0,
      blocked_settlement_cases: ['REVIEW-101', 'REVIEW-102'],
    });
    openFinance();
    fireEvent.click(screen.getByRole('button', { name: /重新整理未結清帳務/ }));

    const result = await screen.findByText(/另有 2 筆需人工核對/);
    expect(result).toHaveAttribute('role', failedCases ? 'alert' : 'status');
    if (!failedCases) expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(result).toHaveTextContent('已掃描 6 筆，更新 1 筆（略過 2 筆 Root 核銷或已結清）');
    expect(result).not.toHaveTextContent('REVIEW-101');

    const toggle = screen.getByText('查看 2 筆待核對案號');
    const details = toggle.closest('details');
    expect(details).not.toHaveAttribute('open');
    fireEvent.click(toggle);
    expect(details).toHaveAttribute('open');
    expect(screen.getByText('REVIEW-101')).toBeVisible();
    expect(screen.getByText('REVIEW-102')).toBeVisible();

    fireEvent.click(screen.getByRole('button', { name: '關閉帳務重整提示' }));
    expect(result).not.toBeInTheDocument();
    expect(toggle).not.toBeInTheDocument();
  });

  it.each([500, 503])('keeps a %s response pending without exposing its original text', async status => {
    const refresh = vi.spyOn(monthlyAccountingClient, 'refreshOpenAccounting')
      .mockRejectedValue(new ApiHttpError(status, 'synthetic_failure', 'SYNTHETIC_INTERNAL_DETAIL'));
    openFinance();
    fireEvent.click(screen.getByRole('button', { name: /重新整理未結清帳務/ }));
    expect(screen.getByRole('button', { name: '重新整理中…' })).toBeDisabled();
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('無法確認帳務整理是否完成');
    expect(alert).toHaveTextContent('畫面上的現有資料仍保留');
    expect(alert).toHaveTextContent('請稍後重新查詢目前帳務');
    expect(screen.queryByText(/SYNTHETIC_INTERNAL_DETAIL/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已掃描/)).not.toBeInTheDocument();
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: /重新整理未結清帳務/ })).toBeEnabled();
  });

  it('shows the 409 reason and clears the error when a subsequent refresh succeeds', async () => {
    const refresh = vi.spyOn(monthlyAccountingClient, 'refreshOpenAccounting')
      .mockRejectedValueOnce(new ApiHttpError(409, 'synthetic_blocker', '已有帳務作業正在進行。'))
      .mockResolvedValueOnce({
        as_of: '2026-11-01T00:00:00Z', scanned_cases: 3, scanned_open_cases: 3,
        updated_cases: 1, skipped_root_or_settled_cases: 2, skipped_root_settled_cases: 2,
        updated_order_due_dates: 0, updated_staff_obligations: 0, updated_installments: 0, updated_refunds: 0,
        failed_cases: 0, rebalanced_installments: 0, synced_projections: 0, blocked_settlement_cases: [],
      });
    openFinance();
    fireEvent.click(screen.getByRole('button', { name: /重新整理未結清帳務/ }));
    expect(await screen.findByText('已有帳務作業正在進行。')).toHaveAttribute('role', 'alert');
    fireEvent.click(screen.getByRole('button', { name: /重新整理未結清帳務/ }));
    expect(await screen.findByText(/已掃描 3 筆，更新 1 筆/)).toHaveAttribute('role', 'status');
    expect(screen.queryByText('已有帳務作業正在進行。')).not.toBeInTheDocument();
    expect(refresh).toHaveBeenCalledTimes(2);
  });
});
