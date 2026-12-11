import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FinanceMonthlyAccounting } from '../../../../../../../components/FinanceMonthlyAccounting';
import { FinanceReceivableItems } from '../../../../../../../components/FinanceReceivableItems';
import { monthlyAccountingClient, type MonthlyAccountingReport } from '../../../../../../../api/finance_import/monthly_accounting_client';
vi.mock(import('../../../../../../../api/finance_import/monthly_accounting_client'), async importOriginal => ({
  ...await importOriginal(),
  monthlyAccountingClient: { refreshOpenAccounting:vi.fn(), query:vi.fn(), receivables:vi.fn(), download:vi.fn(), marker:vi.fn(), mark:vi.fn() },
}));

function report(): MonthlyAccountingReport {
  return {start_month:'2026-09',end_month:'2026-10',category:'subsidy',as_of:'2026-10-30',excluded_cases:['H1'],undated_item_count:1,rows:[
    {month:'2026-09',expected_in_ntd:10000,received_ntd:10000,remaining_in_ntd:0,expected_out_ntd:0,paid_ntd:0,remaining_out_ntd:0,other_in_ntd:0,other_out_ntd:0,cash_in_ntd:0,cash_out_ntd:0,items:[{case_no:'S1',client_name:'client',identity:'first',direction:'receivable',label:'第一期',party:'client',due_date:'2026-09-20',expected_ntd:10000,actual_ntd:10000,noncash_ntd:0,remaining_ntd:0}],bank_facts:[]},
    {month:'2026-10',expected_in_ntd:0,received_ntd:0,remaining_in_ntd:0,expected_out_ntd:0,paid_ntd:0,remaining_out_ntd:0,other_in_ntd:0,other_out_ntd:0,cash_in_ntd:100000,cash_out_ntd:0,items:[],bank_facts:[{identity:'b1',occurred_on:'2026-10-10',direction:'in',amount_ntd:9000,cases:['S1']},{identity:'b2',occurred_on:'2026-10-12',direction:'in',amount_ntd:1000,cases:['S1']},{identity:'government',occurred_on:'2026-10-15',direction:'in',amount_ntd:90000,cases:['S1','S2']}]},
  ]};
}
afterEach(() => vi.useRealTimers());
function openDue() {
  fireEvent.click(screen.getByRole('tab', { name: '到期款進度' }));
}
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
  it('defaults to Taipei current month and reuses one report across the three tabs', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-12-01T00:00:00+08:00'));
    vi.mocked(monthlyAccountingClient.query).mockImplementation(async range => {
      const empty = { ...report().rows[1], cash_in_ntd: 0, bank_facts: [] };
      return { ...report(), ...range, rows: ['2026-11', '2026-12', '2027-01', '2027-02']
        .filter(month => month >= range.start_month && month <= range.end_month).map(month => ({ ...empty, month })) };
    });
    render(<FinanceMonthlyAccounting onCase={vi.fn()} onPayableReview={vi.fn()} />);
    await waitFor(() => expect(monthlyAccountingClient.query).toHaveBeenCalledWith(
      { start_month: '2026-12', end_month: '2026-12', category: 'all' }, expect.any(AbortSignal),
    ));
    expect(screen.getByLabelText('起始月份')).toHaveValue('2026-12');
    expect(screen.getByLabelText('結束月份')).toHaveValue('2026-12');
    const pills = within(screen.getByRole('group', { name: '快速區間' }));
    expect(pills.getAllByRole('button').map(button => button.textContent)).toEqual(['本月', '上個月', '近三個月']);
    expect(pills.getByRole('button', { name: '本月' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('tab', { name: '帳戶備款明細' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('button', { name: '匯出應付帳款 Excel（會計十欄版）' })).toBeVisible();

    openDue();
    expect(await screen.findByRole('button', { name: '下載每月摘要 Excel' })).toBeVisible();
    expect(screen.queryByRole('heading', { name: '差額認列 · 依確認處理月份' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: '已核銷收付款' }));
    expect(screen.getByRole('heading', { name: '差額認列 · 依確認處理月份' })).toBeVisible();
    expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);

    fireEvent.click(pills.getByRole('button', { name: '上個月' }));
    await waitFor(() => expect(monthlyAccountingClient.query).toHaveBeenLastCalledWith(
      { start_month: '2026-11', end_month: '2026-11', category: 'all' }, expect.any(AbortSignal),
    ));
    fireEvent.change(screen.getByLabelText('案件類別'), { target: { value: 'non_citizen' } });
    fireEvent.click(pills.getByRole('button', { name: '近三個月' }));
    await waitFor(() => expect(monthlyAccountingClient.query).toHaveBeenLastCalledWith(
      { start_month: '2026-12', end_month: '2027-02', category: 'non_citizen' }, expect.any(AbortSignal),
    ));
    fireEvent.click(screen.getByRole('tab', { name: '帳戶備款明細' }));
    const table = within(await screen.findByRole('table', { name: '各月帳戶備款一覽表' }));
    expect(table.getAllByRole('rowheader').map(row => row.textContent)).toEqual(['2026-12', '2027-01', '2027-02', '區間合計']);
    expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(3);
    fireEvent.click(pills.getByRole('button', { name: '本月' }));
    await waitFor(() => expect(monthlyAccountingClient.query).toHaveBeenLastCalledWith(
      { start_month: '2026-12', end_month: '2026-12', category: 'non_citizen' }, expect.any(AbortSignal),
    ));
  });
  it('opens single-month payout details and totals the selected bank locally', async () => {
    const data = report(), item = data.rows[0].items[0];
    const sinopac = { ...item, case_no: 'CLIENT', direction: 'payable' as const, remaining_ntd: 3000,
      label: '自備段', payout_account: 'sinopac' as const };
    const taishin = { ...sinopac, case_no: 'SUBSIDY', remaining_ntd: 12000,
      label: '補助段', payout_account: 'taishin' as const };
    const range = { start_month: '2026-10', end_month: '2026-10', category: 'all' as const };
    vi.mocked(monthlyAccountingClient.query).mockResolvedValue({ ...data, ...range, rows: [
      { ...data.rows[1], items: [sinopac, taishin], remaining_out_ntd: 15000, sinopac_out_ntd: 3000, taishin_out_ntd: 12000 },
    ] });
    render(<FinanceMonthlyAccounting initialRange={range} onCase={vi.fn()} />);
    const table = within(await screen.findByRole('table', { name: '2026-10 待付明細' }));
    expect(table.getByRole('row', { name: /CLIENT/ })).toBeVisible();
    expect(table.getByRole('row', { name: /SUBSIDY/ })).toBeVisible();
    expect(screen.getByText('小計 2 筆 · NT$ 15,000')).toBeVisible();
    expect(screen.queryByRole('table', { name: '各月帳戶備款一覽表' })).not.toBeInTheDocument();
    expect(screen.queryByText(/尚未確定撥款日/)).not.toBeInTheDocument();
    const filters = within(screen.getByRole('group', { name: '撥款帳戶' }));
    fireEvent.click(filters.getByRole('button', { name: '台新' }));
    expect(table.queryByRole('row', { name: /CLIENT/ })).not.toBeInTheDocument();
    expect(screen.getByText('小計 1 筆 · NT$ 12,000')).toBeVisible();
    fireEvent.click(filters.getByRole('button', { name: '永豐' }));
    expect(table.queryByRole('row', { name: /SUBSIDY/ })).not.toBeInTheDocument();
    expect(screen.getByText('小計 1 筆 · NT$ 3,000')).toBeVisible();
    expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: '匯出應付帳款 Excel（會計十欄版）' }));
    expect(screen.getByLabelText('選擇出款月份')).toHaveValue('2026-10');
  });
  it('shows three interval cards and only positive payables in forecast detail', async () => {
    const data = report();
    const [september, october] = data.rows;
    const payable = { ...september.items[0], identity:'staff:subsidy', direction:'payable' as const,
      label:'薪資・補助段', staff_id:19, staff_union_no:'E019', party:'陳月嫂', due_date:'2026-10-15', expected_ntd:12000, actual_ntd:0, remaining_ntd:12000, payout_account:'taishin' as const };
    vi.mocked(monthlyAccountingClient.query).mockResolvedValue({
      ...data, undated_payable_ntd:2000, undated_items:[{...payable,identity:'staff:undated',due_date:null,expected_ntd:2000,remaining_ntd:2000}],
      rows:[{...september,sinopac_out_ntd:0,taishin_out_ntd:0},
        {...october,expected_out_ntd:14000,remaining_out_ntd:13000,sinopac_out_ntd:0,taishin_out_ntd:12000,
          items:[payable,{...payable,identity:'other',case_no:'UNCLASSIFIED',expected_ntd:1000,remaining_ntd:1000,payout_account:null},
            {...payable,identity:'paid',case_no:'PAID',actual_ntd:12000,remaining_ntd:0}, ...september.items]}],
    });
    const open = vi.fn();
    render(<FinanceMonthlyAccounting initialRange={{start_month:'2026-09',end_month:'2026-10',category:'subsidy'}} onCase={open}/>);
    const table = within(await screen.findByRole('table',{name:'各月帳戶備款一覽表'}));
    expect(table.getAllByRole('columnheader').map(cell => cell.textContent)).toEqual(['撥款月份','永豐需準備','台新需準備','合計需準備','明細']);
    const summary = within(screen.getByLabelText('2026-09 ～ 2026-10 備款摘要'));
    expect(summary.getAllByRole('article')).toHaveLength(3);
    expect(summary.getByText('2026-09 ～ 2026-10 總計需準備').parentElement).toHaveTextContent('NT$ 13,000');
    expect(summary.getByText('永豐帳戶需準備').parentElement).toHaveTextContent('NT$ 0');
    expect(summary.getByText('台新帳戶需準備').parentElement).toHaveTextContent('NT$ 12,000');
    expect(summary.getByText('待撥款 2 筆')).toBeVisible();
    expect(screen.getByText(/另有 NT\$ 1,000 的待付未分配出款銀行/)).toBeVisible();
    expect(table.getByRole('row', { name: /區間合計/ })).toHaveTextContent('NT$ 13,000');
    expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);

    fireEvent.click(table.getByRole('button',{name:'查看 2026-10 待付明細'}));
    expect(screen.getAllByText('E019 陳月嫂').length).toBeGreaterThan(0);
    const detail = within(screen.getByRole('table',{name:'2026-10 待付明細'}));
    expect(detail.getByRole('row',{name:/S1.*台新.*薪資/})).toHaveTextContent('NT$ 12,000');
    expect(detail.getByRole('row',{name:/UNCLASSIFIED.*未分配/})).toHaveTextContent('NT$ 1,000');
    expect(detail.queryByRole('row',{name:/PAID|第一期/})).not.toBeInTheDocument();
    fireEvent.click(within(detail.getByRole('row',{name:/UNCLASSIFIED/})).getByRole('button',{name:'查看案件'}));
    expect(open).toHaveBeenCalledWith('UNCLASSIFIED');

    const undated = screen.getByText(/另有 1 筆.*NT\$ 2,000.*尚未確定撥款日/);
    const disclosure = undated.closest('details');
    expect(disclosure).not.toHaveAttribute('open');
    fireEvent.click(undated);
    expect(disclosure).toHaveAttribute('open');
    expect(screen.getByRole('table',{name:'未排期應付明細'})).toHaveTextContent('NT$ 2,000');
    fireEvent.click(screen.getByRole('button',{name:'匯出應付帳款 Excel（會計十欄版）'}));
    expect(screen.getByLabelText('選擇出款月份')).toHaveValue('2026-10');
  });
  it('keeps due progress available when a shared bank source cannot be split across the selected scope',async()=>{
    const data={...report(),cash_unavailable_reason:'mixed_accounting_bank_scope' as const,rows:report().rows.map(row=>({...row,cash_in_ntd:null,cash_out_ntd:null,bank_facts:[]}))};
    vi.mocked(monthlyAccountingClient.query).mockResolvedValue(data);
    render(<FinanceMonthlyAccounting initialRange={{start_month:'2026-09',end_month:'2026-10',category:'subsidy'}} onCase={vi.fn()}/>);
    openDue();
    expect(await screen.findByText('每月到期款進度')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab',{name:'已核銷收付款'}));
    expect(screen.getByRole('status')).toHaveTextContent('無法正確拆分已核銷收付款');
    expect(screen.getByRole('button',{name:'下載每月摘要 Excel'})).toBeDisabled();
    expect(screen.queryByText('已核銷入款')).not.toBeInTheDocument();
  });
  it('shows monthly rows, switches cash basis and expands individual bank sources',async()=>{
    render(<FinanceMonthlyAccounting initialRange={{start_month:'2026-09',end_month:'2026-10',category:'subsidy'}} onCase={vi.fn()}/>);
    openDue();
    expect(await screen.findByText('每月到期款進度')).toBeInTheDocument();
    expect(screen.getByText(/歷史人工核銷案件 1 案/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab',{name:'已核銷收付款'}));
    fireEvent.click(screen.getAllByRole('button',{name:'展開明細'})[1]);
    const details=screen.getByRole('region',{name:'2026-10明細'});
    expect(within(details).getByText('b1')).toBeInTheDocument();expect(within(details).getByText('b2')).toBeInTheDocument();
    expect(within(details).getAllByText('government')).toHaveLength(1);
    fireEvent.keyDown(screen.getByRole('tab',{name:'已核銷收付款'}),{key:'ArrowLeft'});
    expect(screen.getByRole('tab',{name:'到期款進度'})).toHaveAttribute('aria-selected','true');
  });
  it('keeps the last valid result for an invalid range and disables download when empty',async()=>{
    render(<FinanceMonthlyAccounting initialRange={{start_month:'2026-09',end_month:'2026-10',category:'subsidy'}} onCase={vi.fn()}/>);
    openDue();
    await screen.findByText('每月到期款進度');fireEvent.change(screen.getByLabelText('起始月份'),{target:{value:'2026-11'}});fireEvent.click(screen.getByRole('button',{name:'查詢'}));
    expect(screen.getByRole('alert')).toHaveTextContent('起始月份不可晚於');expect(screen.getByText('每月到期款進度')).toBeVisible();
    expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(1);
    vi.mocked(monthlyAccountingClient.query).mockResolvedValue({...report(),rows:[]});
    fireEvent.change(screen.getByLabelText('結束月份'),{target:{value:'2026-12'}});fireEvent.click(screen.getByRole('button',{name:'查詢'}));
    expect(await screen.findByText('所選月份沒有資料，請調整月份或案件類別。')).toBeInTheDocument();expect(screen.getByRole('button',{name:'下載每月摘要 Excel'})).toBeDisabled();
    expect(monthlyAccountingClient.query).toHaveBeenLastCalledWith(
      { start_month: '2026-11', end_month: '2026-12', category: 'subsidy' }, expect.any(AbortSignal));
  });
});

it('retains each monthly mode expansion across mode switches and refreshes',async()=>{
 const open=vi.fn(),range={start_month:'2026-09',end_month:'2026-10',category:'subsidy' as const};
 const view=render(<FinanceMonthlyAccounting initialRange={range} onCase={open}/>);
 openDue();
 await screen.findByText('每月到期款進度');
 fireEvent.click(screen.getAllByRole('button',{name:'展開明細'})[0]);
 fireEvent.click(within(screen.getByRole('region',{name:'2026-09明細'})).getByRole('button',{name:'處理案件'}));expect(open).toHaveBeenCalledWith('S1');
 fireEvent.click(screen.getByRole('tab',{name:'已核銷收付款'}));
 fireEvent.click(screen.getAllByRole('button',{name:'展開明細'})[1]);
 fireEvent.click(within(screen.getByRole('region',{name:'2026-10明細'})).getAllByRole('button',{name:'S1'})[0]);expect(open).toHaveBeenLastCalledWith('S1');
 fireEvent.click(screen.getByRole('tab',{name:'到期款進度'}));expect(screen.getByRole('region',{name:'2026-09明細'})).toBeInTheDocument();
 view.rerender(<FinanceMonthlyAccounting initialRange={range} onCase={open} revision={1}/>);
 await waitFor(()=>expect(monthlyAccountingClient.query).toHaveBeenCalledTimes(2));
 expect(screen.getByRole('region',{name:'2026-09明細'})).toBeInTheDocument();
 fireEvent.click(screen.getByRole('tab',{name:'已核銷收付款'}));expect(screen.getByRole('region',{name:'2026-10明細'})).toBeInTheDocument();
});
