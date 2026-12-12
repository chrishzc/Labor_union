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
    await screen.findByRole('tab', { name: '待撥款明細（出）' });
    expect(monthlyAccountingClient.query).toHaveBeenCalledWith(
      { start_month: '2026-12', end_month: '2026-12', category: 'all' }, expect.any(AbortSignal),
    );
    expect(screen.getByLabelText('起始月份')).toHaveValue('2026-12');
    expect(screen.getByLabelText('結束月份')).toHaveValue('2026-12');
    expect(within(screen.getByRole('group', { name: '快速區間' })).getAllByRole('button').map(button => button.textContent))
      .toEqual(['本月', '上個月', '近三個月']);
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
    const table = within(await screen.findByRole('table', { name: '待撥款明細' }));
    expect(table.getByRole('row', { name: /CASE-A/ })).toHaveTextContent(/E019 陳月嫂.*月嫂付款・自付段.*2,000.*3,000/);
    expect(table.getByRole('row', { name: /CASE-B/ })).toHaveTextContent('月嫂付款・補助段');
    expect(screen.getByLabelText('收支總覽')).toHaveTextContent('NT$ 15,000');
    const months = within(screen.getByRole('group', { name: '月份' }));
    fireEvent.click(months.getByRole('button', { name: '2026-10' }));
    expect(table.queryByRole('row', { name: /CASE-A/ })).not.toBeInTheDocument();
    expect(screen.getByLabelText('收支總覽')).not.toHaveTextContent('NT$ 15,000');
    expect(screen.getByLabelText('收支總覽')).toHaveTextContent('NT$ 12,000');
    expect(screen.getByText('顯示 1 筆・待付合計 NT$ 12,000')).toBeVisible();
    const bank = within(screen.getByRole('group', { name: '撥款帳戶' }));
    fireEvent.click(bank.getByRole('button', { name: '永豐（0）' }));
    expect(screen.getByText('目前條件下沒有待撥款項目。')).toBeVisible();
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
    fireEvent.click(screen.getByRole('button',{name:'查詢'}));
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
