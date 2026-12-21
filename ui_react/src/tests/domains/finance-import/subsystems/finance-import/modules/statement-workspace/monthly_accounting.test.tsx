import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FinanceMonthlyAccounting } from '../../../../../../../components/FinanceMonthlyAccounting';
import { accountsPayableExportClient } from '../../../../../../../api/accounts_payable/accounts_payable_export_client';
import { accountsPayableQueryClient } from '../../../../../../../api/accounts_payable/accounts_payable_query_client';
import { FinanceReceivableItems } from '../../../../../../../components/FinanceReceivableItems';
import { monthlyAccountingClient, type MonthlyAccountingReport } from '../../../../../../../api/finance_import/monthly_accounting_client';
vi.mock(import('../../../../../../../api/finance_import/monthly_accounting_client'), async importOriginal => ({
  ...await importOriginal(),
  monthlyAccountingClient: { refreshOpenAccounting:vi.fn(), query:vi.fn(), receivables:vi.fn(), download:vi.fn(), marker:vi.fn(), mark:vi.fn() },
}));

function report(): MonthlyAccountingReport {
  return {start_month:'2026-09',end_month:'2026-10',category:'subsidy',as_of:'2026-10-30',excluded_cases:['H1'],undated_item_count:1, prior_overdue_receivable_count: 0, prior_overdue_receivable_ntd: 0, earliest_prior_overdue_month: null,rows:[
    {month:'2026-09',expected_in_ntd:10000,received_ntd:10000,remaining_in_ntd:0,expected_out_ntd:0,paid_ntd:0,remaining_out_ntd:0,other_in_ntd:0,other_out_ntd:0,cash_in_ntd:0,cash_out_ntd:0,items:[{case_no:'S1',client_name:'client',identity:'first',direction:'receivable',label:'第一期',party:'client',due_date:'2026-09-20',expected_ntd:10000,actual_ntd:10000,noncash_ntd:0,remaining_ntd:0}],bank_facts:[]},
    {month:'2026-10',expected_in_ntd:0,received_ntd:0,remaining_in_ntd:0,expected_out_ntd:0,paid_ntd:0,remaining_out_ntd:0,other_in_ntd:0,other_out_ntd:0,cash_in_ntd:100000,cash_out_ntd:0,items:[],bank_facts:[{identity:'b1',occurred_on:'2026-10-10',direction:'in',amount_ntd:9000,cases:['S1']},{identity:'b2',occurred_on:'2026-10-12',direction:'in',amount_ntd:1000,cases:['S1']},{identity:'government',occurred_on:'2026-10-15',direction:'in',amount_ntd:90000,cases:['S1','S2']}]},
  ]};
}
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });
beforeEach(()=>{vi.clearAllMocks();vi.mocked(monthlyAccountingClient.query).mockResolvedValue(report());});
describe('每月帳務',()=>{
  it('queries receivables by month and keeps undated receivables in the pending view',async()=>{
    const due=report().rows[0].items;
    vi.mocked(monthlyAccountingClient.receivables).mockResolvedValue({due_month:'2026-09',category:'subsidy',items:due,undated_count:1});
    const open=vi.fn(),filters=vi.fn();
    const view=render(<FinanceReceivableItems initialFilters={{month:'2026-09',category:'subsidy',status:'all',search:''}} onCase={open} onFiltersChange={filters}/>);
    fireEvent.click(await screen.findByRole('button',{name:'查看案件'}));expect(open).toHaveBeenCalledWith('S1');
    fireEvent.change(screen.getByLabelText('到期月份'),{target:{value:'2026-10'}});fireEvent.click(screen.getByRole('button',{name:'查詢'}));
    await waitFor(()=>expect(monthlyAccountingClient.receivables).toHaveBeenLastCalledWith('2026-10','subsidy',false,expect.any(AbortSignal)));
    expect(filters).toHaveBeenLastCalledWith(expect.objectContaining({month:'2026-10'}));
    view.unmount();
    vi.mocked(monthlyAccountingClient.receivables).mockResolvedValue({due_month:null,category:'subsidy',items:[{...due[0],due_date:null}],undated_count:1});
    render(<FinanceReceivableItems undatedOnly onCase={open}/>);
    expect(await screen.findByRole('heading',{name:'未定到期日的應收款'})).toBeInTheDocument();
    await waitFor(()=>expect(monthlyAccountingClient.receivables).toHaveBeenLastCalledWith(null,'subsidy',true,expect.any(AbortSignal)));
    expect(screen.queryByLabelText('到期月份')).not.toBeInTheDocument();
  });

  it('defaults to Taipei current month with visible query controls and only two open-balance views', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-12-01T00:00:00+08:00'));
    render(<FinanceMonthlyAccounting onCase={vi.fn()} />);
    await screen.findByRole('tab', { name: '應付明細（出）' });
    expect(monthlyAccountingClient.query).toHaveBeenCalledWith(
      { start_month: '2026-12', end_month: '2026-12', category: 'all' }, expect.any(AbortSignal),
    );
    expect(screen.getByLabelText('起始月份')).toHaveValue('2026-12');
    expect(screen.getByLabelText('結束月份')).toHaveValue('2026-12');
    expect(within(screen.getByRole('group', { name: '快速月份' })).getAllByRole('button').map(button => button.textContent))
      .toEqual(['上個月', '本月 (12月)', '下個月 (1月)']);
    expect(screen.getByRole('button', { name: /進階：多月區間/ })).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(screen.getByRole('button', { name: /進階：多月區間/ }));
    expect(screen.getByLabelText('起始月份')).toBeVisible();
    expect(screen.getAllByRole('tab')).toHaveLength(2);
    expect(screen.queryByText('查未列入原因')).not.toBeInTheDocument();
    expect(screen.queryByText('永豐帳戶需準備')).not.toBeInTheDocument();
    expect(screen.queryByText(/差額認列|已核銷收付款/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '下載每月摘要 Excel' })).toBeVisible();
    expect(screen.getByRole('button', { name: '匯出應付帳款 Excel（會計十欄版）' })).toBeVisible();
  });

  it('uses the same month for totals and flat rows, retaining exact labels and staff identity', async () => {
    vi.spyOn(accountsPayableQueryClient, 'query').mockResolvedValue({
      target_payment_date: '2026-10-15', rows: [], row_count: 0, total_amount_ntd: 0,
      preflight: { needs_refresh_count: 0, refresh_breakdown: '', blocked_settlement_cases: [], unselected_scheme_cases: [] },
    });
    const data = report(), [sep, oct] = data.rows;
    const sinopac = { ...sep.items[0], case_no: 'CASE-A', identity: 'a', party: '陳月嫂', staff_id: 19,
      staff_union_no: 'E019', direction: 'payable' as const, expected_ntd: 5000, actual_ntd: 1000, noncash_ntd: 1000,
      remaining_ntd: 3000, label: '月嫂付款・自付段', payout_account: 'sinopac' as const };
    const taishin = { ...sinopac, case_no: 'CASE-B', identity: 'b', due_date: '2026-10-15',
      expected_ntd: 12000, actual_ntd: 0, noncash_ntd: 0, remaining_ntd: 12000,
      label: '月嫂付款・補助段', payout_account: 'taishin' as const };
    vi.mocked(monthlyAccountingClient.query).mockResolvedValue({ ...data, rows: [
      { ...sep, items: [sinopac], expected_out_ntd: 5000, remaining_out_ntd: 3000 },
      { ...oct, items: [taishin], expected_out_ntd: 12000, remaining_out_ntd: 12000 },
    ] });
    const open = vi.fn();
    render(<FinanceMonthlyAccounting initialRange={{ start_month: '2026-09', end_month: '2026-10', category: 'subsidy' }} onCase={open} />);
    const table = within(await screen.findByRole('table', { name: '應付明細' }));
    expect(table.getByRole('row', { name: /CASE-A/ })).toHaveTextContent(/E019 陳月嫂.*月嫂付款・自付段.*2,000.*3,000/);
    expect(table.getByRole('row', { name: /CASE-B/ })).toHaveTextContent('月嫂付款・補助段');
    expect(screen.getByLabelText('收支總覽')).toHaveTextContent('NT$ 15,000');
    const months = within(screen.getByRole('group', { name: '月份' }));
    fireEvent.click(months.getByRole('button', { name: '2026-10' }));
    expect(table.queryByRole('row', { name: /CASE-A/ })).not.toBeInTheDocument();
    expect(screen.getByLabelText('收支總覽')).not.toHaveTextContent('NT$ 15,000');
    expect(screen.getByLabelText('收支總覽')).toHaveTextContent('NT$ 12,000');
    expect(screen.getByText('顯示 1 筆・應付合計 NT$ 12,000・待付餘額 NT$ 12,000')).toBeVisible();
    const bank = within(screen.getByRole('group', { name: '撥款帳戶' }));
    fireEvent.click(bank.getByRole('button', { name: '永豐（0）' }));
    expect(screen.getByText('目前條件下沒有應付項目。')).toBeVisible();
    fireEvent.click(bank.getByRole('button', { name: '台新（1）' }));
    fireEvent.click(screen.getByRole('button', { name: '查看案件' }));
    expect(open).toHaveBeenCalledWith('CASE-B');
    expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: '匯出應付帳款 Excel（會計十欄版）' }));
    expect(screen.getByLabelText('選擇出款月份')).toHaveValue('2026-10');
  });

  it('does not mix prior receivables into current totals and expands into overdue receipts', async () => {
    const data = report(), [sep, oct] = data.rows;
    const prior = { ...sep.items[0], case_no: 'PAST', label: '第二期', due_date: '2026-09-20', remaining_ntd: 7000 };
    const future = { ...prior, case_no: 'FUTURE', due_date: '2026-10-31' };
    vi.mocked(monthlyAccountingClient.query)
      .mockResolvedValueOnce({
        ...data, start_month: '2026-10', rows: [{ ...oct, items: [future], expected_in_ntd: 10000, remaining_in_ntd: 7000 }],
        prior_overdue_receivable_count: 1, prior_overdue_receivable_ntd: 7000, earliest_prior_overdue_month: '2026-09',
      }).mockResolvedValueOnce({
        ...data, rows: [{ ...sep, items: [prior], remaining_in_ntd: 7000 },
          { ...oct, items: [future], expected_in_ntd: 10000, remaining_in_ntd: 7000 }],
      });
    render(<FinanceMonthlyAccounting initialRange={{ start_month: '2026-10', end_month: '2026-10', category: 'subsidy' }} onCase={vi.fn()} />);
    expect(await screen.findByText(/另有前期.*未計入本期應收/)).toHaveTextContent('NT$ 7,000');
    expect(screen.getByLabelText('收支總覽')).toHaveTextContent('NT$ 10,000');
    expect(screen.getByLabelText('收支總覽')).not.toHaveTextContent('NT$ 14,000');
    fireEvent.click(screen.getByRole('button', { name: '拉進區間查看' }));
    const receipts = within(await screen.findByRole('table', { name: '未核銷收款明細' }));
    expect(receipts.getByRole('row', { name: /PAST.*第二期.*已逾期/ })).toBeVisible();
    expect(receipts.queryByRole('row', { name: /FUTURE/ })).not.toBeInTheDocument();
    expect(screen.getByRole('tab', { name: '未核銷收款（進）' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('button', { name: '已逾期' })).toHaveAttribute('aria-pressed', 'true');
    expect(monthlyAccountingClient.query).toHaveBeenLastCalledWith(
      { start_month: '2026-09', end_month: '2026-10', category: 'subsidy' }, expect.any(AbortSignal),
    );
  });

  it('shows loaded prior arrears for a month slice and reuses the same query', async () => {
    const data = report(), [sep, oct] = data.rows;
    const prior = { ...sep.items[0], case_no: 'PRIOR-FROM-RANGE', actual_ntd: 0, remaining_ntd: 10000 };
    vi.mocked(monthlyAccountingClient.query).mockResolvedValue({ ...data, rows: [
      { ...sep, received_ntd: 0, remaining_in_ntd: 10000, items: [prior] }, oct,
    ] });
    render(<FinanceMonthlyAccounting initialRange={{ start_month: '2026-09', end_month: '2026-10', category: 'subsidy' }}
      onCase={vi.fn()} />);
    expect(screen.queryByText(/另有前期/)).not.toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: '2026-10' }));
    expect(screen.getByText(/另有前期.*未計入本期應收/)).toHaveTextContent('2026-10 以前');
    expect(screen.getByText(/另有前期.*未計入本期應收/)).toHaveTextContent('NT$ 10,000');
    expect(screen.getByLabelText('收支總覽')).not.toHaveTextContent('NT$ 10,000');
    fireEvent.click(screen.getByRole('button', { name: '拉進區間查看' }));
    expect(screen.getByRole('row', { name: /PRIOR-FROM-RANGE.*已逾期/ })).toBeVisible();
    expect(screen.getByRole('button', { name: '已逾期' })).toHaveAttribute('aria-pressed', 'true');
    expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);
  });

  it('keeps the last valid overview when an invalid range is entered', async () => {
    render(<FinanceMonthlyAccounting initialRange={{start_month:'2026-09',end_month:'2026-10',category:'subsidy'}} onCase={vi.fn()} />);
    await screen.findByLabelText('收支總覽');
    fireEvent.change(screen.getByLabelText('起始月份'), { target:{ value:'2026-11' } });
    fireEvent.click(screen.getByRole('button',{name:'套用區間查詢'}));
    expect(screen.getByRole('alert')).toHaveTextContent('起始月份不可晚於');
    expect(screen.getByLabelText('收支總覽')).toBeVisible();
    expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);
  });
});

it('FLS-H01: opens a labelled scroll region, displays the preflight blocker and cancels without exporting', async () => {
  const month = '2026-09';
  vi.spyOn(accountsPayableQueryClient, 'query').mockResolvedValue({
    target_payment_date: `${month}-15`, row_count: 0, total_amount_ntd: 0, rows: [],
    preflight: { needs_refresh_count: 1, refresh_breakdown: '待補日期', blocked_settlement_cases: [], unselected_scheme_cases: [] },
  });
  const download = vi.spyOn(accountsPayableExportClient, 'download').mockRejectedValue(new Error('synthetic export rejected'));
  render(<FinanceMonthlyAccounting initialRange={{ start_month: month, end_month: month, category: 'all' }} onCase={vi.fn()} />);
  const trigger = screen.getByRole('button', { name: '匯出應付帳款 Excel（會計十欄版）' });
  trigger.focus();
  fireEvent.click(trigger);
  const modal = await screen.findByRole('dialog', { name: '匯出應付帳款 Excel（會計十欄版）' });
  const content = within(modal).getByRole('region', { name: '出款月份及預檢結果' });
  expect(content).toHaveAttribute('tabindex', '0');
  expect(await within(content).findByText('待補日期')).toBeVisible();
  expect(within(modal).getByRole('button', { name: '確認匯出 Excel' })).toBeVisible();
  fireEvent.click(within(modal).getByRole('button', { name: '取消' }));
  expect(modal).not.toBeInTheDocument();
  expect(download).not.toHaveBeenCalled();
  expect(trigger).toHaveFocus();
});

it('shows reconciled payables while keeping reconciled receivables hidden, and adds unassigned filter when needed', async () => {
    const data = report();
    const base = data.rows[0].items[0];
    const paidPayable = { ...base, case_no: 'PAID-OUT', identity: 'p1', direction: 'payable' as const,
      label: '補助款退還', due_date: '2027-01-15', expected_ntd: 12000, actual_ntd: 12000, noncash_ntd: 0,
      remaining_ntd: 0, payout_account: 'taishin' as const };
    const sinopacPayable = { ...base, case_no: 'ADV-OUT', identity: 'p2', direction: 'payable' as const,
      label: '薪資', due_date: '2027-01-15', expected_ntd: 18000, actual_ntd: 0, noncash_ntd: 0,
      remaining_ntd: 18000, payout_account: 'sinopac' as const };
    const forecastPayable = { ...base, case_no: 'FCST-OUT', identity: 'forecast-staff:FCST-OUT', direction: 'payable' as const,
      label: '月嫂付款（預估）', due_date: '2027-01-15', expected_ntd: 24000, actual_ntd: 0, noncash_ntd: 0,
      remaining_ntd: 24000, payout_account: null };
    const unassignedPayable = { ...forecastPayable, case_no: 'UNASSIGNED-OUT', identity: 'p3', label: '未分配薪資', expected_ntd: 6000, remaining_ntd: 6000 };
    const paidReceivable = { ...base, case_no: 'PAID-IN', identity: 'r1', direction: 'receivable' as const,
      label: '第一期', due_date: '2027-01-10', expected_ntd: 10000, actual_ntd: 10000, noncash_ntd: 0, remaining_ntd: 0 };
    vi.mocked(monthlyAccountingClient.query).mockResolvedValue({
      ...data,
      start_month: '2027-01',
      end_month: '2027-01',
      as_of: '2027-01-10',
      rows: [{
        ...data.rows[0],
        month: '2027-01',
        expected_out_ntd: 36000,
        paid_ntd: 12000,
        remaining_out_ntd: 24000,
        items: [paidPayable, sinopacPayable, unassignedPayable, paidReceivable],
        forecast_items: [forecastPayable],
        bank_facts: [],
      }],
    });
    render(<FinanceMonthlyAccounting initialRange={{ start_month: '2027-01', end_month: '2027-01', category: 'all' }} onCase={vi.fn()} />);
    const table = within(await screen.findByRole('table', { name: '應付明細' }));
    expect(table.getByRole('row', { name: /PAID-OUT/ })).toBeInTheDocument();
    expect(table.getByRole('row', { name: /ADV-OUT/ })).toBeInTheDocument();
    expect(table.getByRole('row', { name: /UNASSIGNED-OUT/ })).toBeInTheDocument();
    const bank = within(screen.getByRole('group', { name: '撥款帳戶' }));
    expect(bank.getByRole('button', { name: '全部（3）' })).toBeInTheDocument();
    expect(bank.getByRole('button', { name: '永豐（1）' })).toBeInTheDocument();
    expect(bank.getByRole('button', { name: '台新（1）' })).toBeInTheDocument();
    expect(bank.getByRole('button', { name: '未分配（1）' })).toBeInTheDocument();
    expect(screen.getByText('顯示 3 筆・應付合計 NT$ 36,000・待付餘額 NT$ 24,000')).toBeVisible();
    expect(table.queryByRole('row', { name: /FCST-OUT/ })).not.toBeInTheDocument();
    expect(within(screen.getByRole('table', { name: '月嫂付款預估' })).getByRole('row', { name: /FCST-OUT/ })).toBeInTheDocument();
    expect(screen.getByText('預估合計 NT$ 24,000')).toBeVisible();
    fireEvent.click(bank.getByRole('button', { name: '未分配（1）' }));
    expect(table.queryByRole('row', { name: /PAID-OUT/ })).not.toBeInTheDocument();
    expect(table.getByRole('row', { name: /UNASSIGNED-OUT/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: '未核銷收款（進）' }));
    expect(screen.getByText('目前條件下沒有未核銷收款項目。')).toBeVisible();
  });


it('falls back to all payables when the selected month no longer has unassigned rows', async () => {
  const data = report();
  const base = data.rows[0].items[0];
  const payable = { ...base, direction: 'payable' as const, expected_ntd: 100, remaining_ntd: 100 };
  const january = { ...data.rows[0], month: '2027-01',
    items: [{ ...payable, identity: 'SYN-JAN', case_no: 'SYN-JAN', payout_account: null }] };
  const february = { ...data.rows[0], month: '2027-02',
    items: [{ ...payable, identity: 'SYN-FEB', case_no: 'SYN-FEB', payout_account: 'sinopac' as const }] };
  vi.mocked(monthlyAccountingClient.query).mockResolvedValue({ ...data, rows: [january, february] });
  render(<FinanceMonthlyAccounting initialRange={{ start_month: '2027-01', end_month: '2027-02', category: 'all' }} onCase={vi.fn()} />);
  fireEvent.click(await screen.findByRole('button', { name: '未分配（1）' }));
  fireEvent.click(screen.getByRole('button', { name: '2027-02' }));
  expect(screen.getByRole('button', { name: '全部（1）' })).toHaveAttribute('aria-pressed', 'true');
  expect(within(screen.getByRole('table', { name: '應付明細' })).getByRole('row', { name: /SYN-FEB/ })).toBeInTheDocument();
});

it('browses calendar years without loading and selects a month with the existing query and category', async () => {
  render(<FinanceMonthlyAccounting initialRange={{ start_month: '2026-12', end_month: '2026-12', category: 'all' }} onCase={vi.fn()} />);
  const grid = within(screen.getByRole('group', { name: '選擇月份' }));
  expect(grid.getAllByRole('button')).toHaveLength(12);
  expect(grid.getByRole('button', { name: /2026 年 12 月/ })).toHaveAttribute('aria-pressed', 'true');
  await waitFor(() => expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1));
  fireEvent.click(screen.getByRole('button', { name: '下一年' }));
  expect(grid.getByRole('button', { name: '2027 年 1 月，未查詢' })).toBeVisible();
  expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);
  fireEvent.click(grid.getByRole('button', { name: '2027 年 1 月，未查詢' }));
  await waitFor(() => expect(monthlyAccountingClient.query).toHaveBeenLastCalledWith(
    { start_month: '2027-01', end_month: '2027-01', category: 'all' }, expect.any(AbortSignal)));
  fireEvent.change(screen.getByLabelText('案件類別'), { target: { value: 'non_citizen' } });
  await waitFor(() => expect(monthlyAccountingClient.query).toHaveBeenLastCalledWith(
    { start_month: '2027-01', end_month: '2027-01', category: 'non_citizen' }, expect.any(AbortSignal)));
});

it('wires caregiver and case search to rows, bank amounts and grouped monthly totals without refetching', async () => {
  const data = report();
  const template = { ...data.rows[0].items[0], direction: 'payable' as const, due_date: '2026-09-20',
    client_name: '合成客戶', actual_ntd: 0, noncash_ntd: 0 };
  const a = { ...template, case_no: 'SYN-A01', identity: 'a1', staff_id: 27, staff_union_no: 'E027',
    party: '林示範', expected_ntd: 2000, remaining_ntd: 2000, payout_account: 'sinopac' as const };
  const b = { ...a, case_no: 'SYN-A02', identity: 'a2', expected_ntd: 3000, remaining_ntd: 3000, payout_account: 'taishin' as const };
  const c = { ...a, case_no: 'SYN-B01', identity: 'b1', staff_id: 91, staff_union_no: 'E091',
    party: '另一月嫂', expected_ntd: 6000, remaining_ntd: 6000 };
  const refund = { ...template, case_no: 'SYN-C01', identity: 'c1', label: '客戶退款', party: '合成客戶',
    expected_ntd: 4000, remaining_ntd: 4000, payout_account: null };
  vi.mocked(monthlyAccountingClient.query).mockResolvedValue({ ...data, rows: [
    { ...data.rows[0], items: [a, b, c, refund], expected_out_ntd: 15000, remaining_out_ntd: 15000 },
  ] });
  const onCase = vi.fn();
  render(<FinanceMonthlyAccounting initialRange={{ start_month: '2026-09', end_month: '2026-09', category: 'all' }} onCase={onCase} />);
  const table = within(await screen.findByRole('table', { name: '應付明細' }));
  const search = screen.getByRole('searchbox', { name: '月嫂／案件快速搜尋' });
  fireEvent.change(search, { target: { value: 'ｅ０２７' } });
  expect(table.getByRole('row', { name: /SYN-A01/ })).toBeVisible();
  expect(table.queryByRole('row', { name: /SYN-B01|SYN-C01/ })).not.toBeInTheDocument();
  expect(screen.getByLabelText('依篩選的應付總覽')).toHaveTextContent('NT$ 5,000');
  expect(within(screen.getByLabelText('依篩選的應付總覽')).getByText('永豐應付').parentElement).toHaveTextContent('NT$ 2,000');
  fireEvent.click(screen.getByRole('button', { name: '依月嫂彙總' }));
  const groups = within(screen.getByLabelText('依月嫂彙總'));
  expect(groups.getByText('2 案／2 筆')).toBeInTheDocument();
  expect(groups.getByText('應付 NT$ 5,000')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '逐筆明細' }));
  fireEvent.change(search, { target: { value: 'SYN-A02' } });
  expect(within(screen.getByRole('table', { name: '應付明細' })).queryByRole('row', { name: /SYN-A01/ })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '查看案件' }));
  expect(onCase).toHaveBeenCalledWith('SYN-A02');
  fireEvent.click(screen.getByRole('button', { name: '清除搜尋' }));
  fireEvent.click(screen.getByRole('button', { name: '客戶退款／補助退還（1）' }));
  expect(within(screen.getByRole('table', { name: '應付明細' })).getByRole('row', { name: /SYN-C01/ })).toBeVisible();
  expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);
});
