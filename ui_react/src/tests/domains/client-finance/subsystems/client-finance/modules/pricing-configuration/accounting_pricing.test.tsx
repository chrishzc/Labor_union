import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { accountingPricingClient, pricingPolicyDraft, type CasePricing, type PricingCatalog } from '../../../../../../../api/client_finance/accounting_pricing_client';
import { ApiHttpError, ApiNetworkError } from '../../../../../../../api/shared/typed_errors';
import { AccountingParametersPage } from '../../../../../../../pages/AccountingParametersPage';
import { CasePricingAdjustmentPanel } from '../../../../../../../components/CasePricingAdjustmentPanel';
import { UnsavedChangesProvider, useUnsavedNavigation } from '../../../../../../../components/UnsavedChanges';

vi.mock('../../../../../../../api/client_finance/accounting_pricing_client', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../../../../../api/client_finance/accounting_pricing_client')>();
  return { ...actual, accountingPricingClient: { catalog: vi.fn(), savePolicy: vi.fn(), queryCase: vi.fn(), previewCase: vi.fn(), applyCase: vi.fn() } };
});

const current: CasePricing = { case_no: 'synthetic-case', revision: 0, source: 'policy',
  terms: { identity_name: '補助市民', rule: 'social', subsidy_hours: 120,
    client: { covered: 350, excess: 350 }, payroll: { covered: 350, excess: 350 } },
  impact: { covered_hours: 120, excess_hours: 40, client_amount: 14000, staff_covered_amount: 42000,
    staff_excess_amount: 14000, case_total_amount: 56000, union_income_amount: 0, staff_total_amount: 56000, subsidy_amount: 42000, subsidy_return_amount: 0 } };

beforeEach(() => { vi.resetAllMocks(); });

describe('歷史服務完成個案計價', () => {
  it('服務量缺證據時顯示待核對，不把未知的整案金額當成零', async () => {
    const historical: CasePricing = { ...current, historical: true, impact: { ...current.impact,
      covered_hours: null, excess_hours: null, client_amount: null, subsidy_amount: null,
      subsidy_return_amount: null, case_total_amount: null, staff_total_amount: null } };
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(historical);
    vi.mocked(accountingPricingClient.previewCase).mockImplementation(async (_case, candidate) => ({
      current: historical, candidate, before: historical.impact, after: historical.impact,
      preview_fingerprint: 'c'.repeat(64), historical_plan: { client_updates: [], staff_updates: [], persons: [],
        pending: ['historical_pricing_total_service_hours_required'], client_exempt: false, client_delta: null, subsidy_delta: null },
    }));
    render(<UnsavedChangesProvider><CasePricingAdjustmentPanel caseNo="synthetic-case" revision={0} onCommitted={vi.fn(async () => {})} onStateChange={vi.fn()} /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('月嫂用盡後時薪'), { target: { value: '360' } });
    fireEvent.click(screen.getByRole('button', { name: '預覽歷史計價更正' }));
    await screen.findByRole('region', { name: '歷史計價更正預覽' });
    expect(within(screen.getByRole('row', { name: /客戶應收計算額/ })).getAllByRole('cell', { name: '待核對' })).toHaveLength(3);
    expect(within(screen.getByRole('row', { name: /補助計算額/ })).getAllByRole('cell', { name: '待核對' })).toHaveLength(3);
    expect(screen.getByText('整案服務時數尚未確認，客戶與補助差額待核對。')).toBeInTheDocument();
    expect(accountingPricingClient.applyCase).not.toHaveBeenCalled();
  });

  it('先預覽逐人差額，確認後使用原預覽並讀回待核對結果', async () => {
    const historical: CasePricing = { ...current, historical: true, accounting_pending: [] };
    const pending = ['historical_pricing_original_installments_required'];
    const committed = vi.fn(async () => {});
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(historical);
    vi.mocked(accountingPricingClient.previewCase).mockImplementation(async (_case, candidate) => ({
      current: historical, candidate, before: historical.impact,
      after: { ...historical.impact, staff_total_amount: 56400 }, preview_fingerprint: 'a'.repeat(64),
      historical_plan: { client_updates: [], staff_updates: [], pending, client_exempt: false,
        client_delta: 0, subsidy_delta: 0,
        persons: [{ assignment_identity: 'assignment:1', staff_id: 1, staff_name: '甲月嫂', hours: 80, before_amount: 28000, after_amount: 28400, delta: 400 },
          { assignment_identity: 'assignment:2', staff_id: 2, staff_name: '乙月嫂', hours: 40, before_amount: 14000, after_amount: 14000, delta: 0 }] },
    }));
    vi.mocked(accountingPricingClient.applyCase).mockImplementation(async (_case, terms) => {
      vi.mocked(accountingPricingClient.queryCase).mockResolvedValue({ ...historical, revision: 1, terms, accounting_pending: pending });
      return { revision: 1, accounting_pending: pending };
    });
    render(<UnsavedChangesProvider><CasePricingAdjustmentPanel caseNo="synthetic-case" revision={0} onCommitted={committed} onStateChange={vi.fn()} /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('月嫂用盡後時薪'), { target: { value: '360' } });
    fireEvent.click(screen.getByRole('button', { name: '預覽歷史計價更正' }));
    await screen.findByRole('region', { name: '歷史計價更正預覽' });
    expect(accountingPricingClient.applyCase).not.toHaveBeenCalled();
    expect(within(screen.getByRole('row', { name: /甲月嫂/ })).getByRole('cell', { name: 'NT$ 28,400' })).toBeInTheDocument();
    expect(within(screen.getByRole('row', { name: /乙月嫂/ })).getByRole('cell', { name: '40' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '確認歷史計價更正' }));
    await screen.findByText('更正及可確認差額已儲存並讀回；部分帳務仍待核對。');
    expect(accountingPricingClient.applyCase).toHaveBeenCalledWith('synthetic-case', expect.objectContaining({ payroll: { covered: 350, excess: 360 } }), 0, '', expect.any(String), 'a'.repeat(64));
    expect(committed).toHaveBeenCalledTimes(1);
    expect(accountingPricingClient.queryCase).toHaveBeenCalledTimes(2);
    expect(screen.getByText('缺少可唯一辨識的原客戶期款，客戶端差額待核對。')).toBeInTheDocument();
    expect(screen.queryByText('本案人工計價已儲存並確認；帳務已同步。')).not.toBeInTheDocument();
  });

  it('預覽後修改參數須重新預覽，免自備不顯示待建期款', async () => {
    const historical: CasePricing = { ...current, historical: true };
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(historical);
    vi.mocked(accountingPricingClient.previewCase).mockImplementation(async (_case, candidate) => ({
      current: historical, candidate, before: current.impact, after: current.impact, preview_fingerprint: 'b'.repeat(64),
      historical_plan: { client_updates: [], staff_updates: [], persons: [], pending: [], client_exempt: true, client_delta: 0, subsidy_delta: 0 },
    }));
    render(<UnsavedChangesProvider><CasePricingAdjustmentPanel caseNo="synthetic-case" revision={0} onCommitted={vi.fn(async () => {})} onStateChange={vi.fn()} /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('月嫂用盡後時薪'), { target: { value: '360' } });
    fireEvent.click(screen.getByRole('button', { name: '預覽歷史計價更正' }));
    await screen.findByText('本案已確認免自備，無須新增客戶期款。');
    fireEvent.change(screen.getByLabelText('補助時數上限（小時）'), { target: { value: '100' } });
    expect(screen.queryByRole('region', { name: '歷史計價更正預覽' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '預覽歷史計價更正' })).toBeEnabled();
    expect(accountingPricingClient.applyCase).not.toHaveBeenCalled();
  });
});

describe('Standalone accounting parameter policy', () => {
  it('renames a legacy draft by its rule while preserving historical amounts and custom identities', async () => {
    const policy = { effective_on: '2026-10-29', identities: [
      { ...current.terms, identity_name: '補助市民', rule: 'citizen' as const, subsidy_hours: 40, client: { covered: 300, excess: 320 }, payroll: { covered: 300, excess: 310 } },
      { ...current.terms, identity_name: '社福' },
      { ...current.terms, identity_name: '原民', rule: 'citizen' as const, subsidy_hours: 80 },
    ], twins_client: { covered: 450, excess: 460 }, twins_payroll: { covered: 450, excess: 470 }, indigenous_deposit_service_days: 3 };
    const original = structuredClone(policy);
    const draft = pricingPolicyDraft(policy);
    expect(draft.identities.map(item => item.identity_name)).toEqual(['一般市民', '補助市民', '原住民']);
    expect(draft.identities.map(item => item.daily_subsidy_hours)).toEqual([4, 8, 8]);
    expect(draft.identities.map(({ identity_name: _name, deposit_service_days: _days, daily_subsidy_hours: _daily, ...terms }) => terms))
      .toEqual(policy.identities.map(({ identity_name: _name, ...terms }) => terms));
    expect(draft.identities[2].deposit_service_days).toBe(3);
    vi.mocked(accountingPricingClient.catalog).mockResolvedValue({ revision: 7, versions: [{ revision: 7, policy, actor: 'synthetic-admin', reason: '' }] });
    render(<UnsavedChangesProvider><AccountingParametersPage /></UnsavedChangesProvider>);
    expect(await screen.findByLabelText('一般市民 補助上限')).toHaveValue(40);
    expect(screen.getByLabelText('補助市民 補助上限')).toHaveValue(120);
    expect(screen.getByLabelText('原住民 補助上限')).toHaveValue(80);
    fireEvent.click(screen.getByRole('tab', { name: '版本紀錄' }));
    fireEvent.click(screen.getByRole('button', { name: '版本 7' }));
    expect(screen.getByText('原版本名稱：補助市民')).toBeInTheDocument();
    expect(screen.getByText('原版本名稱：社福')).toBeInTheDocument();
    expect(screen.getByText('原版本名稱：原民')).toBeInTheDocument();
    expect(screen.getByLabelText('社福 補助上限')).toHaveValue(120);
    expect(screen.getByLabelText('社福 補助上限')).toBeDisabled();
    expect(screen.getByLabelText('社福 訂金天數')).toHaveValue(0);
    expect(screen.getByLabelText('原民 訂金天數')).toHaveValue(3);
    expect(policy).toEqual(original);
    expect(accountingPricingClient.savePolicy).not.toHaveBeenCalled();
  });

  it('saves independent deposit days and excess rates by identity and reads back the new version', async () => {
    let catalog: PricingCatalog = { revision: 0, versions: [] };
    vi.mocked(accountingPricingClient.catalog).mockImplementation(async () => structuredClone(catalog));
    vi.mocked(accountingPricingClient.savePolicy).mockImplementation(async (policy, revision, reason) => {
      catalog = { revision: revision + 1, versions: [{ revision: revision + 1, policy, actor: 'synthetic-admin', reason }] };
      return { revision: revision + 1 };
    });
    render(<UnsavedChangesProvider><AccountingParametersPage /></UnsavedChangesProvider>);
    const excess = await screen.findByLabelText('補助市民 客戶用盡後時薪');
    expect(screen.getByLabelText('原住民 訂金天數')).toHaveAttribute('placeholder', '5');
    expect(screen.getByLabelText('補助市民 訂金天數')).toHaveAttribute('placeholder', '0');
    fireEvent.change(screen.getByLabelText('原住民 訂金天數'), { target: { value: '5' } });
    fireEvent.change(screen.getByLabelText('一般市民 訂金天數'), { target: { value: '0' } });
    fireEvent.change(screen.getByLabelText('非市民 訂金天數'), { target: { value: '2' } });
    fireEvent.change(excess, { target: { value: '300' } });
    fireEvent.change(screen.getByLabelText('補助市民 月嫂用盡後時薪'), { target: { value: '310' } });
    expect(screen.getByLabelText('補助市民 客戶補助內時薪')).toHaveValue(350);
    expect(screen.getByLabelText('補助市民 月嫂補助內時薪')).toHaveValue(350);
    expect(screen.queryByLabelText('沿用身分規則')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '新增身分' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('變更說明（選填）')).not.toBeRequired();
    fireEvent.click(screen.getByRole('button', { name: '儲存新版本' }));
    await screen.findByText('版本 1 已儲存；依生效日期套用新案件。');
    expect(accountingPricingClient.savePolicy).toHaveBeenCalledTimes(1);
    const saved = vi.mocked(accountingPricingClient.savePolicy).mock.calls[0][0];
    expect(saved.indigenous_deposit_service_days).toBeUndefined();
    expect(saved.identities.map(item => item.deposit_service_days)).toEqual([0, null, 2, 5]);
    expect(saved.identities.find(item => item.identity_name === '補助市民')?.payroll).toEqual({ covered: 350, excess: 310 });
    expect(screen.queryByRole('tab', { name: '收款帳戶' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: '版本紀錄' }));
    await screen.findByText('synthetic-admin');
    fireEvent.click(screen.getByRole('button', { name: '版本 1' }));
    expect(screen.getByLabelText('原住民 訂金天數')).toHaveValue(5);
    expect(screen.getByLabelText('一般市民 訂金天數')).toHaveValue(0);
    expect(screen.getByLabelText('補助市民 訂金天數')).toHaveValue(0);
    expect(screen.getByLabelText('原住民 訂金天數')).toBeDisabled();
  });
});

describe('Subsidy pricing protections', () => {
  it.each(['citizen', 'social'] as const)('keeps historical unequal %s rates readable and blocks save until equal', async rule => {
    const legacy: CasePricing = { ...current, terms: { ...current.terms, rule, client: { covered: 301, excess: 330 }, payroll: { covered: 300, excess: 310 } } };
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(legacy);
    vi.mocked(accountingPricingClient.applyCase).mockImplementation(async (_case, terms) => {
      vi.mocked(accountingPricingClient.queryCase).mockResolvedValue({ ...legacy, revision: 1, terms });
      return { revision: 1 };
    });
    render(<UnsavedChangesProvider><CasePricingAdjustmentPanel caseNo="synthetic-case" revision={0} onCommitted={vi.fn(async () => {})} onStateChange={vi.fn()} /></UnsavedChangesProvider>);
    await screen.findByText('補助範圍內的客戶時薪與月嫂時薪必須相等，才能向政府報帳。');
    const save = screen.getByRole('button', { name: '儲存本案調整' });
    fireEvent.change(screen.getByLabelText('客戶用盡後時薪'), { target: { value: '340' } });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(accountingPricingClient.applyCase).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('月嫂補助內時薪'), { target: { value: '301' } });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await screen.findByText('本案人工計價已儲存並確認；帳務已同步。');
    const terms = vi.mocked(accountingPricingClient.applyCase).mock.calls[0][1];
    expect(terms.client).toEqual({ covered: 301, excess: 340 });
    expect(terms.payroll).toEqual({ covered: 301, excess: 310 });
    expect(accountingPricingClient.previewCase).not.toHaveBeenCalled();
  });

  it('shows disabled zero non-citizen subsidy fields and keeps self-pay editable', async () => {
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue({ ...current, terms: { ...current.terms, identity_name: '非市民', rule: 'non_citizen', subsidy_hours: 0, client: { covered: 0, excess: 330 }, payroll: { covered: 0, excess: 310 } } });
    render(<UnsavedChangesProvider><CasePricingAdjustmentPanel caseNo="synthetic-case" revision={0} onCommitted={vi.fn(async () => {})} onStateChange={vi.fn()} /></UnsavedChangesProvider>);
    for (const label of ['補助時數上限（小時）', '客戶補助內時薪', '月嫂補助內時薪']) {
      const field = await screen.findByLabelText(label);
      expect(field).toHaveValue(0); expect(field).toBeDisabled();
    }
    expect(screen.getByLabelText('客戶用盡後時薪')).toHaveValue(330);
    expect(screen.getByLabelText('月嫂用盡後時薪')).toHaveValue(310);
    fireEvent.change(screen.getByLabelText('客戶用盡後時薪'), { target: { value: '340' } });
    expect(screen.getByRole('button', { name: '儲存本案調整' })).toBeEnabled();
  });

  it('protects identity and twins policy settings, with zero non-citizen covered rates', async () => {
    vi.mocked(accountingPricingClient.catalog).mockResolvedValue({ revision: 0, versions: [] });
    render(<UnsavedChangesProvider><AccountingParametersPage /></UnsavedChangesProvider>);
    expect(await screen.findByLabelText('非市民 客戶補助內時薪')).toHaveValue(0);
    expect(screen.getByLabelText('非市民 月嫂補助內時薪')).toHaveValue(0);
    expect(screen.getByRole('rowheader', { name: '非市民（不適用補助）' })).toBeInTheDocument();
    expect(screen.getByLabelText('非市民 月嫂補助內時薪')).toBeDisabled();
    expect(screen.getByLabelText('非市民 客戶用盡後時薪')).toHaveValue(320);
    fireEvent.change(screen.getByLabelText('補助市民 客戶補助內時薪'), { target: { value: '351' } });
    const save = screen.getByRole('button', { name: '儲存新版本' });
    expect(save).toBeDisabled();
    expect(save).toHaveAccessibleDescription('補助市民：補助內時薪必須相等（351 ≠ 350）。');
    fireEvent.change(screen.getByLabelText('補助市民 月嫂補助內時薪'), { target: { value: '351' } });
    expect(save).toBeEnabled();
    expect(save).not.toHaveAttribute('aria-describedby');
    fireEvent.change(screen.getByLabelText('雙胞胎客戶補助內時薪'), { target: { value: '451' } });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText('雙胞胎月嫂補助內時薪'), { target: { value: '451' } });
    expect(save).toBeEnabled();
    expect(accountingPricingClient.savePolicy).not.toHaveBeenCalled();
  });
});

describe('Client registry case pricing section', () => {
  it('saves directly with a blank reason and preserves one command key after an uncertain apply', async () => {
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(current);
    vi.mocked(accountingPricingClient.previewCase).mockImplementation(async (_case, terms) => ({ current, candidate: terms,
      before: current.impact, after: { ...current.impact, client_amount: 12000 }, preview_fingerprint: 'a'.repeat(64) }));
    vi.mocked(accountingPricingClient.applyCase).mockRejectedValueOnce(new ApiNetworkError()).mockImplementationOnce(async (_case, terms) => {
      vi.mocked(accountingPricingClient.queryCase).mockResolvedValue({ ...current, revision: 1, source: 'manual', terms });
      return { revision: 1 };
    });
    const committed = vi.fn(async () => {});
    render(<UnsavedChangesProvider><CasePricingAdjustmentPanel caseNo="synthetic-case" revision={0} onCommitted={committed} onStateChange={vi.fn()} /></UnsavedChangesProvider>);
    await screen.findByLabelText('客戶用盡後時薪');
    expect(screen.getByRole('button', { name: '儲存本案調整' })).toBeDisabled();
    expect(screen.queryByLabelText('補助給付方式')).not.toBeInTheDocument();
    expect(document.querySelector('input[type=date]')).toBeNull();
    fireEvent.change(screen.getByLabelText('客戶用盡後時薪'), { target: { value: '300' } });
    expect(screen.queryByText('影響預覽')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '預覽影響' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('調整原因（選填）')).not.toBeRequired();
    fireEvent.click(screen.getByRole('button', { name: '儲存本案調整' }));
    expect(accountingPricingClient.previewCase).not.toHaveBeenCalled();
    await screen.findByRole('button', { name: '重試原操作與回讀' });
    expect(screen.getByLabelText('客戶用盡後時薪')).toBeDisabled();
    expect(screen.queryByRole('button', { name: '重新讀取本案參數' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重試原操作與回讀' }));
    await screen.findByText('本案人工計價已儲存並確認；帳務已同步。');
    const calls = vi.mocked(accountingPricingClient.applyCase).mock.calls;
    expect(calls).toHaveLength(2);
    expect(calls[0][3]).toBe('');
    expect(calls[1]).toEqual(calls[0]);
    expect(committed).toHaveBeenCalledTimes(1);
  });

  it.each(['case_pricing_stale', 'case_pricing_preview_stale', 'pricing_write_conflict'])('reloads the draft after %s and saves against the latest revision', async code => {
    const initial = { ...current, revision: 2 };
    const latest: CasePricing = { ...initial, revision: 3, source: 'manual', terms: {
      ...initial.terms, identity_name: '社福', payroll: { ...initial.terms.payroll, excess: 380 },
    } };
    let completeReload: (value: CasePricing) => void = () => {};
    const reload = new Promise<CasePricing>(resolve => { completeReload = resolve; });
    const queryCase = vi.mocked(accountingPricingClient.queryCase);
    queryCase.mockResolvedValueOnce(initial).mockRejectedValueOnce(new ApiNetworkError()).mockReturnValueOnce(reload);
    const applyCase = vi.mocked(accountingPricingClient.applyCase);
    applyCase.mockRejectedValueOnce(new ApiHttpError(409, code, 'changed')).mockImplementationOnce(async (_case, terms) => {
      queryCase.mockResolvedValueOnce({ ...latest, revision: 4, terms });
      return { revision: 4 };
    });
    const committed = vi.fn(async () => {});
    render(<UnsavedChangesProvider><CasePricingAdjustmentPanel caseNo="synthetic-case" revision={0} onCommitted={committed} onStateChange={vi.fn()} /></UnsavedChangesProvider>);

    const rate = await screen.findByLabelText('客戶用盡後時薪');
    const reason = screen.getByLabelText('調整原因（選填）');
    const save = screen.getByRole('button', { name: '儲存本案調整' });
    fireEvent.change(rate, { target: { value: '300' } });
    fireEvent.change(reason, { target: { value: '更正費率' } });
    fireEvent.click(screen.getByRole('button', { name: '重新讀取本案參數' }));
    await screen.findByText('尚有未儲存的修改，請先儲存或取消修改。');
    expect(queryCase).toHaveBeenCalledTimes(1);
    expect(rate).toHaveValue(300);

    fireEvent.click(save);
    await screen.findByText('計價資料已變更，請重新查詢後再儲存。');
    expect(applyCase).toHaveBeenCalledTimes(1);
    expect(applyCase.mock.calls[0][2]).toBe(2);
    const reloadButton = screen.getByRole('button', { name: '重新讀取本案參數' });
    fireEvent.click(reloadButton);
    expect(queryCase).toHaveBeenCalledTimes(2);
    await screen.findByText('未能讀取最新計價資料，草稿已保留。請再試一次。');
    expect(save).toBeDisabled();
    expect(rate).toHaveValue(300);
    expect(reason).toHaveValue('更正費率');

    fireEvent.click(reloadButton);
    expect(queryCase).toHaveBeenCalledTimes(3);
    fireEvent.change(rate, { target: { value: '310' } });
    fireEvent.change(reason, { target: { value: '更正自費費率' } });
    completeReload(latest);
    await screen.findByText(/版本 3/);
    expect(screen.getByRole('status')).toHaveTextContent('請核對');
    expect(rate).toHaveValue(310);
    expect(screen.getByLabelText('月嫂用盡後時薪')).toHaveValue(380);
    expect(reason).toHaveValue('更正自費費率');
    expect(applyCase).toHaveBeenCalledTimes(1);
    expect(committed).not.toHaveBeenCalled();

    fireEvent.click(save);
    await screen.findByText('本案人工計價已儲存並確認；帳務已同步。');
    expect(screen.getByText(/版本 4/)).toBeInTheDocument();
    expect(applyCase).toHaveBeenCalledTimes(2);
    const [, terms, revision, submittedReason, key] = applyCase.mock.calls[1];
    expect(terms).toEqual({ ...latest.terms, client: { ...latest.terms.client, excess: 310 } });
    expect(revision).toBe(3);
    expect(submittedReason).toBe('更正自費費率');
    expect(key).not.toBe(applyCase.mock.calls[0][4]);
    expect(queryCase).toHaveBeenCalledTimes(4);
    expect(committed).toHaveBeenCalledTimes(1);
  });

  function NavigationHarness() {
    const [open, setOpen] = useState(true);
    const { requestLeave } = useUnsavedNavigation();
    return <><button onClick={() => requestLeave(() => setOpen(false))}>關閉案件</button>{open
      ? <CasePricingAdjustmentPanel caseNo="synthetic-case" revision={0} onCommitted={async () => {}} onStateChange={() => {}} />
      : <p>已離開案件</p>}</>;
  }

  it('protects close and browser unload, and saves before leaving without a preview', async () => {
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(current);
    vi.mocked(accountingPricingClient.applyCase).mockImplementation(async (_case, terms) => {
      vi.mocked(accountingPricingClient.queryCase).mockResolvedValue({ ...current, revision: 1, source: 'manual', terms });
      return { revision: 1 };
    });
    render(<UnsavedChangesProvider><NavigationHarness /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('月嫂用盡後時薪'), { target: { value: '310' } });
    const unload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '關閉案件' }));
    let dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('350')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: '繼續編輯' }));
    expect(screen.getByLabelText('月嫂用盡後時薪')).toHaveValue(310);
    fireEvent.click(screen.getByRole('button', { name: '關閉案件' }));
    dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '儲存變更並離開' }));
    await screen.findByText('已離開案件');
    expect(accountingPricingClient.previewCase).not.toHaveBeenCalled();
    expect(accountingPricingClient.applyCase).toHaveBeenCalledTimes(1);
    const cleanUnload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(cleanUnload);
    expect(cleanUnload.defaultPrevented).toBe(false);
  });

  it('keeps a rejected save on screen and allows explicit discard without another write', async () => {
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(current);
    vi.mocked(accountingPricingClient.applyCase).mockRejectedValue(new ApiHttpError(409, 'case_pricing_stale', 'changed'));
    render(<UnsavedChangesProvider><NavigationHarness /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('客戶用盡後時薪'), { target: { value: '300' } });
    fireEvent.click(screen.getByRole('button', { name: '關閉案件' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '儲存變更並離開' }));
    await screen.findByText('計價資料已變更，請重新查詢後再儲存。');
    await waitFor(() => expect(within(dialog).getByRole('button', { name: '捨棄變更並離開' })).toBeEnabled());
    expect(screen.queryByText('已離開案件')).not.toBeInTheDocument();
    expect(screen.getByLabelText('客戶用盡後時薪')).toHaveValue(300);
    fireEvent.click(within(dialog).getByRole('button', { name: '捨棄變更並離開' }));
    await screen.findByText('已離開案件');
    expect(accountingPricingClient.applyCase).toHaveBeenCalledTimes(1);
  });

  it('shows precise message when refund recipient snapshot is missing', async () => {
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(current);
    vi.mocked(accountingPricingClient.applyCase).mockRejectedValue(new ApiHttpError(422, 'client_refund_recipient_snapshot_missing', '計價資料不完整或不符合規則。'));
    render(<UnsavedChangesProvider><NavigationHarness /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('客戶用盡後時薪'), { target: { value: '300' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存本案調整' }));
    await screen.findByText('本案調整將產生退款，但缺少客戶退款銀行帳戶；請先至客戶資料補齊退款帳號後再儲存。');
  });

  it('explains a typed historical payable rejection and preserves the rate draft', async () => {
    vi.mocked(accountingPricingClient.queryCase).mockResolvedValue(current);
    vi.mocked(accountingPricingClient.applyCase).mockRejectedValue(new ApiHttpError(409, 'historical_pricing_original_payable_required', '資料已變更，請重新查詢後再儲存。'));
    render(<UnsavedChangesProvider><NavigationHarness /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('月嫂用盡後時薪'), { target: { value: '420' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存本案調整' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('本案缺少原始月嫂應付，請先核對歷史薪資資料。');
    expect(screen.getByLabelText('月嫂用盡後時薪')).toHaveValue(420);
    fireEvent.click(screen.getByRole('button', { name: '重新讀取本案參數' }));
    expect(accountingPricingClient.queryCase).toHaveBeenCalledTimes(1);
  });

  it('saves a future effective-date daily_subsidy_hours policy and reads it back in history without affecting old cases', async () => {
    let catalog: PricingCatalog = {
      revision: 1,
      versions: [{
        revision: 1,
        actor: 'synthetic-admin',
        reason: '初始版本',
        policy: {
          effective_on: '2026-01-01',
          identities: [
            { identity_name: '一般市民', rule: 'citizen', subsidy_hours: 40, daily_subsidy_hours: 4, client: { covered: 300, excess: 400 }, payroll: { covered: 300, excess: 400 } },
            { identity_name: '補助市民', rule: 'social', subsidy_hours: 120, daily_subsidy_hours: 8, client: { covered: 350, excess: 400 }, payroll: { covered: 350, excess: 400 } },
            { identity_name: '非市民', rule: 'non_citizen', subsidy_hours: 0, daily_subsidy_hours: 0, client: { covered: 0, excess: 320 }, payroll: { covered: 0, excess: 320 } },
          ],
          twins_client: { covered: 450, excess: 450 },
          twins_payroll: { covered: 450, excess: 450 },
        },
      }],
    };
    vi.mocked(accountingPricingClient.catalog).mockImplementation(async () => structuredClone(catalog));
    vi.mocked(accountingPricingClient.savePolicy).mockImplementation(async (policy, revision, reason) => {
      catalog = {
        revision: revision + 1,
        versions: [{ revision: revision + 1, policy, actor: 'synthetic-admin', reason }, ...catalog.versions],
      };
      return { revision: revision + 1 };
    });

    render(<UnsavedChangesProvider><AccountingParametersPage /></UnsavedChangesProvider>);
    const citizenDailyInput = await screen.findByLabelText('一般市民 每日最高補助時數上限');
    expect(citizenDailyInput).toHaveValue(4);
    expect(screen.getByLabelText('非市民 每日最高補助時數上限')).toBeDisabled();
    expect(screen.getByLabelText('非市民 每日最高補助時數上限')).toHaveValue(0);

    fireEvent.change(screen.getByLabelText('生效日期'), { target: { value: '2099-12-31' } });
    fireEvent.change(citizenDailyInput, { target: { value: '6' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存新版本' }));
    await screen.findByText('版本 2 已儲存；依生效日期套用新案件。');

    fireEvent.click(screen.getByRole('tab', { name: '版本紀錄' }));
    fireEvent.click(screen.getByRole('button', { name: '版本 2' }));
    expect(screen.getByLabelText('一般市民 每日最高補助時數上限')).toHaveValue(6);
    fireEvent.click(screen.getByRole('button', { name: '版本 1' }));
    expect(screen.getByLabelText('一般市民 每日最高補助時數上限')).toHaveValue(4);
  });
});

describe('FLS-H05 · 帳務參數取消修改守衛', () => {
  it('save and leave keeps the acknowledged value and clears the dirty guard', async () => {
    let catalog: PricingCatalog = { revision: 0, versions: [] };
    vi.mocked(accountingPricingClient.catalog).mockImplementation(async () => structuredClone(catalog));
    vi.mocked(accountingPricingClient.savePolicy).mockImplementation(async (policy, revision, reason) => {
      catalog = { revision: revision + 1, versions: [{ revision: revision + 1, policy, actor: 'synthetic-admin', reason }] };
      return { revision: revision + 1 };
    });
    render(<UnsavedChangesProvider><AccountingParametersPage /></UnsavedChangesProvider>);
    const input = await screen.findByLabelText('補助市民 客戶用盡後時薪');
    fireEvent.change(input, { target: { value: '371' } });
    fireEvent.click(screen.getByRole('button', { name: '取消修改' }));
    const dialog = await screen.findByRole('dialog', { name: '尚有未儲存的變更' });
    fireEvent.click(within(dialog).getByRole('button', { name: '儲存變更並離開' }));
    await screen.findByText('版本 1 已儲存；依生效日期套用新案件。');
    await waitFor(() => expect(dialog).not.toBeInTheDocument());
    expect(input).toHaveValue(371);
    fireEvent.click(screen.getByRole('button', { name: '取消修改' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    fireEvent.change(input, { target: { value: '381' } });
    fireEvent.click(screen.getByRole('button', { name: '取消修改' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '捨棄變更並離開' }));
    expect(input).toHaveValue(371);
    expect(accountingPricingClient.savePolicy).toHaveBeenCalledTimes(1);
    expect(accountingPricingClient.catalog).toHaveBeenCalledTimes(2);
  });

  it('keeps the attempted value after a rejected save and only restores it on explicit discard', async () => {
    vi.mocked(accountingPricingClient.catalog).mockResolvedValue({ revision: 0, versions: [] });
    vi.mocked(accountingPricingClient.savePolicy).mockRejectedValue(new ApiHttpError(409, 'synthetic_conflict', 'synthetic'));
    render(<UnsavedChangesProvider><AccountingParametersPage /></UnsavedChangesProvider>);
    const input = await screen.findByLabelText('補助市民 客戶用盡後時薪');
    const original = (input as HTMLInputElement).valueAsNumber;
    fireEvent.change(input, { target: { value: '371' } });
    fireEvent.click(screen.getByRole('button', { name: '取消修改' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '儲存變更並離開' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('尚有變更未儲存');
    expect(input).toHaveValue(371);
    expect(screen.queryByText(/版本 .*已儲存/)).not.toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: '捨棄變更並離開' }));
    expect(input).toHaveValue(original);
    expect(accountingPricingClient.catalog).toHaveBeenCalledTimes(1);
  });
});

it('FLS-L01: invalid schema values display one alert and do not send a policy write', async () => {
  vi.mocked(accountingPricingClient.catalog).mockResolvedValue({ revision: 0, versions: [] });
  render(<UnsavedChangesProvider><AccountingParametersPage /></UnsavedChangesProvider>);
  fireEvent.change(await screen.findByLabelText('補助市民 客戶用盡後時薪'), { target: { value: '0' } });
  fireEvent.click(screen.getByRole('button', { name: '儲存新版本' }));
  expect(screen.getAllByRole('alert')).toHaveLength(1);
  expect(screen.getByRole('alert')).toHaveTextContent('請確認生效日期、補助時數與時薪。');
  expect(accountingPricingClient.savePolicy).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText('補助市民 客戶補助內時薪'), { target: { value: '351' } });
  expect(screen.getAllByRole('alert')).toHaveLength(1);
  expect(screen.getByRole('alert')).toHaveTextContent('時薪必須相等');
});

it.each([
  [400, { detail: '生效日期錯誤' }, '欄位錯誤（400）：生效日期錯誤'],
  [422, { detail: [{ msg: '時薪須為正整數', input: 'RAW_SECRET' }] }, '欄位錯誤（422）：時薪須為正整數'],
  [401, { detail: 'RAW_SECRET' }, '權限不足（401）：目前帳號僅可檢視，請聯絡工會管理員。'],
  [403, { detail: 'RAW_SECRET' }, '權限不足（403）：目前帳號僅可檢視，請聯絡工會管理員。'],
] as const)('顯示政策儲存具體錯誤 %s，不暴露原始欄位值', async (status, raw, message) => {
  vi.mocked(accountingPricingClient.catalog).mockResolvedValue({ revision: 0, versions: [] });
  vi.mocked(accountingPricingClient.savePolicy).mockRejectedValue(new ApiHttpError(status, 'synthetic_error', 'synthetic', false, raw));
  render(<UnsavedChangesProvider><AccountingParametersPage /></UnsavedChangesProvider>);
  await screen.findByLabelText('補助市民 客戶用盡後時薪');
  fireEvent.click(screen.getByRole('button', { name: '儲存新版本' }));
  expect(await screen.findByRole('alert')).toHaveTextContent(message);
  expect(screen.queryByText(/RAW_SECRET/)).not.toBeInTheDocument();
});
