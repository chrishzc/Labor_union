import {financeQueryError} from './fixtures/finance/typed_query_error';
import {ApiNetworkError} from '../api/shared/typed_errors';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { accountsPayableQueryClient } from '../api/accounts_payable/accounts_payable_query_client';
import type { AccountsPayablePreview } from '../api/accounts_payable/accounts_payable_query_schemas';
import { financeAccountingClient, type SubsidyPlanPreview } from '../api/finance_import/finance_accounting_client';
import { monthlyAccountingClient } from '../api/finance_import/monthly_accounting_client';
import { AccountsPayableExportPreflight } from '../components/AccountsPayableExportPreflight';

afterEach(() => vi.restoreAllMocks());

const candidate = {
  case_no: 'CASE-1', client_name: '測試客戶', identity_status: '一般市民', full_subsidy: false,
  case_total_ntd: 36000, client_paid_ntd: 24000, client_unpaid_ntd: 12000, subsidy_ntd: 12000,
  staff_names: ['E003 測試月嫂'], plan_version: 0,
};
function result(month: string, changes: Partial<AccountsPayablePreview['preflight']> = {}): AccountsPayablePreview {
  return {
    target_payment_date: `${month}-15`, total_amount_ntd: 0, row_count: 0, rows: [],
    preflight: {
      needs_refresh_count: 0, refresh_breakdown: '', blocked_settlement_cases: [], unselected_scheme_cases: [], ...changes,
    },
  };
}
const plan = { case_no: 'CASE-1', version: 0, events: [] };
const planPreview: SubsidyPlanPreview = {
  case_no: 'CASE-1', scheme: 'split', plan_version: 0, subsidy_ntd: 12000, total_ntd: 36000,
  confirmation_only: false, payables: [], blocker: null, preview_fingerprint: 'a'.repeat(64),
};

describe('accounts payable export preflight', () => {
  it('shows typed preflight error and keeps retry available',async()=>{
    const read=vi.spyOn(accountsPayableQueryClient,'query')
      .mockRejectedValueOnce(financeQueryError(422,'accounts_payable_query_invalid','應付帳款查詢條件無效。'))
      .mockResolvedValueOnce(result('2026-11'));
    render(<AccountsPayableExportPreflight month="2026-11" onOpenCase={vi.fn()}/>);
    const alert=await screen.findByRole('alert');
    expect(alert).toHaveTextContent('應付帳款查詢條件無效。');
    expect(alert).toHaveTextContent('accounts_payable_query_invalid');
    expect(alert).not.toHaveTextContent('未公開的診斷資訊');
    fireEvent.click(screen.getByRole('button',{name:'重新查詢預檢'}));
    await screen.findByText('預計匯出總額');
    expect(read).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
  it('uses original fallback for a network error',async()=>{
    vi.spyOn(accountsPayableQueryClient,'query').mockRejectedValueOnce(new ApiNetworkError('private diagnostic'));
    render(<AccountsPayableExportPreflight month="2026-11" onOpenCase={vi.fn()}/>);
    expect(await screen.findByRole('alert')).toHaveTextContent('無法讀取匯出預檢。');
    expect(screen.queryByText(/private diagnostic/)).not.toBeInTheDocument();
  });
  it('ignores an old month rejection when the user switches month',async()=>{
    let reject:(error:unknown)=>void=()=>{};
    const read=vi.spyOn(accountsPayableQueryClient,'query').mockImplementationOnce(()=>new Promise((_,r)=>{reject=r;}))
      .mockResolvedValueOnce(result('2026-12',{needs_refresh_count:1,refresh_breakdown:'新的月份'}));
    const rendered=render(<AccountsPayableExportPreflight month="2026-11" onOpenCase={vi.fn()}/>);
    await waitFor(()=>expect(read).toHaveBeenCalledTimes(1));
    rendered.rerender(<AccountsPayableExportPreflight month="2026-12" onOpenCase={vi.fn()}/>);
    await screen.findByText('新的月份');
    await act(async()=>reject(financeQueryError(409,'old_month','舊月份錯誤')));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
  it('loads each selected month, runs one refresh, and shows settlement blockers', async () => {
    const read = vi.spyOn(accountsPayableQueryClient, 'query')
      .mockResolvedValueOnce(result('2026-11', { needs_refresh_count: 2, refresh_breakdown: '待補日期 2 筆' }))
      .mockResolvedValueOnce(result('2026-12', { needs_refresh_count: 1, refresh_breakdown: '待補日期 1 筆' }))
      .mockResolvedValueOnce(result('2026-12'));
    const refresh = vi.spyOn(monthlyAccountingClient, 'refreshOpenAccounting').mockResolvedValue({
      scanned_open_cases: 3, scanned_cases: 3, skipped_root_or_settled_cases: 1, as_of: "2026-11-01T00:00:00Z", updated_cases: 1, skipped_root_settled_cases: 0, updated_order_due_dates: 0,
      updated_staff_obligations: 0, updated_installments: 0, updated_refunds: 0, failed_cases: 0,
      rebalanced_installments: 1, synced_projections: 1, blocked_settlement_cases: ['CASE-BLOCKED'],
    });
    const onCase = vi.fn();
    const view = render(<AccountsPayableExportPreflight month="2026-11" onOpenCase={onCase} />);
    expect(await screen.findByText('待補日期 2 筆')).toBeVisible();
    view.rerender(<AccountsPayableExportPreflight month="2026-12" onOpenCase={onCase} />);
    expect(await screen.findByText('待補日期 1 筆')).toBeVisible();
    const button = screen.getByRole('button', { name: '一鍵整理並重算分期' });
    fireEvent.click(button);
    fireEvent.click(button);
    const blocked = await screen.findByRole('button', { name: 'CASE-BLOCKED' });
    fireEvent.click(blocked);
    expect(onCase).toHaveBeenCalledWith('CASE-BLOCKED');
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(read.mock.calls.map(([month]) => month)).toEqual(['2026-11', '2026-12', '2026-12']);
  });

  it('blocks unallocated split and only marks a saved case present after the export reads it back', async () => {
    const inserted = result('2026-11');
    inserted.row_count = 1;
    inserted.total_amount_ntd = 3000;
    inserted.rows = [{
      payment_date: '2026-11-15', recipient_name: '測試月嫂', payment_type: 'staff_payable', bank_account: '—',
      bank_code: '012', amount_ntd: 3000, obligation_identities: ['obligation'], case_numbers: ['CASE-1'],
      recipient_identity_card: '—',
    }];
    vi.spyOn(accountsPayableQueryClient, 'query')
      .mockResolvedValueOnce(result('2026-11', { unselected_scheme_cases: [candidate] }))
      .mockResolvedValueOnce(inserted);
    vi.spyOn(financeAccountingClient, 'subsidyPlan').mockResolvedValue(plan);
    vi.spyOn(financeAccountingClient, 'previewSubsidyPlan')
      .mockResolvedValueOnce({ ...planPreview, blocker: '請先核對各月嫂應付並指定各自的補助分攤' })
      .mockResolvedValueOnce({ ...planPreview, scheme: 'advance' });
    const save = vi.spyOn(financeAccountingClient, 'saveSubsidyPlan').mockResolvedValue({
      case_no: 'CASE-1', applied_version: 1, plan: { ...plan, version: 1, events: [{
        version: 1, scheme: 'advance', actor: 'test', created_at: '2026-11-01T12:00:00+08:00',
      }] },
    });
    render(<AccountsPayableExportPreflight month="2026-11" onOpenCase={vi.fn()} />);
    expect(await screen.findByText('未收差額＝補助金額')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: '補選補助方案' }));
    const choices = await screen.findByRole('combobox', { name: '選擇補助方案' });
    fireEvent.change(choices, { target: { value: 'split' } });
    expect(await screen.findByText(/指定各自的補助分攤/)).toBeVisible();
    const submit = screen.getByRole('button', { name: '套用並加入清冊' });
    expect(submit).toBeDisabled();
    expect(save).not.toHaveBeenCalled();
    fireEvent.change(choices, { target: { value: 'advance' } });
    await waitFor(() => expect(submit).toBeEnabled());
    fireEvent.click(submit);
    expect(await screen.findByText('CASE-1 已納入本月匯出清冊。')).toBeVisible();
    expect(save).toHaveBeenCalledExactlyOnceWith('CASE-1',
      { scheme: 'advance', expected_version: 0, preview_fingerprint: 'a'.repeat(64) }, expect.any(String));
    expect(screen.getByText('NT$ 3,000')).toBeVisible();
  });
});
