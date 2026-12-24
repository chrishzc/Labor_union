/**
 * File: case_manual_supplement_workbench.test.tsx
 * Description: 驗證案件抽屜手動補登款項工作台（操作銀行、交易方向、期款對象、金額帶入與自動銷帳提交）。
 */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { CaseManualSupplementWorkbench } from '../../../../../../../components/CaseManualSupplementWorkbench';
import { financeAccountingClient, type AccountingItem, type CaseAccounting } from '../../../../../../../api/finance_import/finance_accounting_client';
import { ApiNetworkError, ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import {UnsavedChangesProvider} from '../../../../../../../components/UnsavedChanges';

vi.mock('../../../../../../../api/finance_import/finance_accounting_client', () => ({
  financeAccountingClient: {
    manualSupplement: vi.fn(),
  },
}));

const mockClientItems: AccountingItem[] = [
  {
    identity: 'client-obligation:115001:deposit',
    direction: 'receivable',
    label: '訂金',
    party: '王小美',
    expected_ntd: 13500,
    actual_ntd: 0,
    remaining_ntd: 13500,
    has_payment: false,
    version: '1',
    due_date: '2026-10-29',
    payment_stage: 'deposit',
  },
  {
    identity: 'client-obligation:115001:first',
    direction: 'receivable',
    label: '第一期',
    party: '王小美',
    expected_ntd: 40500,
    actual_ntd: 0,
    remaining_ntd: 40500,
    has_payment: false,
    version: '1',
    due_date: '2026-11-09',
    payment_stage: 'first',
  },
  {
    identity: 'client-obligation:115001:refund',
    direction: 'payable',
    label: '中途終止退款',
    party: '王小美',
    expected_ntd: 5000,
    actual_ntd: 0,
    remaining_ntd: 5000,
    has_payment: false,
    version: '1',
    due_date: null,
  },
];

const mockStaffItems: AccountingItem[] = [
  {
    identity: 'staff-obligation:115001:service_pay',
    direction: 'payable',
    label: '月嫂服務費',
    party: '陳月嫂',
    expected_ntd: 38000,
    actual_ntd: 0,
    remaining_ntd: 38000,
    has_payment: false,
    version: '1',
    due_date: '2026-12-15',
  },
];

describe('CaseManualSupplementWorkbench', () => {
  const onSuccess = vi.fn();
  const onClose = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(financeAccountingClient.manualSupplement).mockReset();
  });

  it('renders bank selection (永豐, 台新) and default client receipt direction', () => {
    render(
      <CaseManualSupplementWorkbench
        caseNo="115001"
        clientItems={mockClientItems}
        staffItems={mockStaffItems}
        onSuccess={onSuccess}
        onClose={onClose}
      />
    );

    // 驗證標題
    expect(screen.getByText('手動補登款項並自動銷帳')).toBeInTheDocument();

    // 驗證操作銀行選項
    expect(screen.getByLabelText('永豐銀行')).toBeChecked();
    expect(screen.getByLabelText('台新銀行')).not.toBeChecked();

    // 驗證預設交易方向為客戶收款
    expect(screen.getByLabelText('客戶收款（入帳）')).toBeChecked();

    // 驗證沖銷對象預設帶入第一項（訂金）且金額為 13500
    const amountInput = screen.getByLabelText('補登金額 (NT$)') as HTMLInputElement;
    expect(amountInput.value).toBe('13500');
  });

  it('allows switching operation bank to 台新銀行', () => {
    render(
      <CaseManualSupplementWorkbench
        caseNo="115001"
        clientItems={mockClientItems}
        staffItems={mockStaffItems}
        onSuccess={onSuccess}
        onClose={onClose}
      />
    );

    const taishinRadio = screen.getByLabelText('台新銀行');
    fireEvent.click(taishinRadio);
    expect(taishinRadio).toBeChecked();
  });

  it('updates candidate target items and amount when switching to staff salary or client refund', () => {
    render(
      <CaseManualSupplementWorkbench
        caseNo="115001"
        clientItems={mockClientItems}
        staffItems={mockStaffItems}
        onSuccess={onSuccess}
        onClose={onClose}
      />
    );

    // 切換為月嫂薪資
    fireEvent.click(screen.getByLabelText('月嫂薪資（出款）'));
    expect(screen.getByText(/陳月嫂 · 月嫂服務費/)).toBeInTheDocument();
    expect((screen.getByLabelText('補登金額 (NT$)') as HTMLInputElement).value).toBe('38000');

    // 切換為客戶退款
    fireEvent.click(screen.getByLabelText('客戶退款（出款）'));
    expect(screen.getByText(/客戶退款 · 中途終止退款/)).toBeInTheDocument();
    expect((screen.getByLabelText('補登金額 (NT$)') as HTMLInputElement).value).toBe('5000');
  });

  it('submits manual supplement command with bank selection and calls onSuccess', async () => {
    const mockUpdatedCase = { case_no: '115001' } as CaseAccounting;
    vi.mocked(financeAccountingClient.manualSupplement).mockResolvedValue(mockUpdatedCase);

    render(
      <CaseManualSupplementWorkbench
        caseNo="115001"
        clientItems={mockClientItems}
        staffItems={mockStaffItems}
        onSuccess={onSuccess}
        onClose={onClose}
      />
    );

    // 選擇台新銀行
    fireEvent.click(screen.getByLabelText('台新銀行'));

    // 修改補登金額為 10000（部分收款）
    const amountInput = screen.getByLabelText('補登金額 (NT$)');
    fireEvent.change(amountInput, { target: { value: '10000' } });
    fireEvent.change(screen.getByLabelText('核銷方式'), {target: {value: 'partial'}});

    // 輸入備註
    const reasonInput = screen.getByLabelText('備註說明（選填）');
    fireEvent.change(reasonInput, { target: { value: '臨櫃現金存入' } });

    // 提交
    fireEvent.click(screen.getByRole('button', { name: '確認補登並自動銷帳' }));

    await waitFor(() => {
      expect(financeAccountingClient.manualSupplement).toHaveBeenCalledWith(
        '115001',
        expect.objectContaining({
          bank: 'taishin',
          direction: 'client_receipt',
          target_item: 'client-obligation:115001:deposit',
          amount_ntd: 10000,
          settlement_mode: 'partial',
          reason: '臨櫃現金存入',
        }),
        expect.any(String)
      );
      expect(onSuccess).toHaveBeenCalledWith(mockUpdatedCase);
      expect(onClose).toHaveBeenCalled();
    });
  });

  it.each([new ApiNetworkError(),new ApiHttpError(408,'timeout','結果未確認')])('freezes an unknown result and retries the identical command with its original key (%s)', async failure => {
    vi.mocked(financeAccountingClient.manualSupplement).mockRejectedValueOnce(failure)
      .mockResolvedValueOnce({case_no:'115001'} as CaseAccounting);
    render(<UnsavedChangesProvider><CaseManualSupplementWorkbench caseNo="115001" clientItems={mockClientItems} staffItems={mockStaffItems} onSuccess={onSuccess} onClose={onClose}/></UnsavedChangesProvider>);
    fireEvent.change(screen.getByLabelText('核銷方式'), {target:{value:'overage'}});
    fireEvent.change(screen.getByLabelText('補登金額 (NT$)'), {target:{value:'14000'}});
    fireEvent.click(screen.getByRole('button',{name:'確認補登並自動銷帳'}));
    await screen.findByRole('button',{name:'原樣重送並查詢結果'});
    const original = vi.mocked(financeAccountingClient.manualSupplement).mock.calls.at(-1)!;
    expect(original[1].settlement_mode).toBe('overage');
    expect(screen.getByLabelText('補登金額 (NT$)')).toBeDisabled();
    expect(screen.getByLabelText('核銷方式')).toBeDisabled();
    const unload=new Event('beforeunload',{cancelable:true});
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    fireEvent.click(screen.getByRole('button',{name:'原樣重送並查詢結果'}));
    await waitFor(()=>expect(onSuccess).toHaveBeenCalled());
    expect(vi.mocked(financeAccountingClient.manualSupplement).mock.calls.at(-1)).toEqual(original);
  });

  const nextClientItems = mockClientItems.map(item => ({
    ...item, identity: item.identity.replace('115001', 'CASE-B'), expected_ntd: 22000, remaining_ntd: 22000,
  }));
  const nextCase = {case_no: 'CASE-B'} as CaseAccounting;

  function caseView(caseNo: string) {
    return <CaseManualSupplementWorkbench caseNo={caseNo}
      clientItems={caseNo === 'CASE-B' ? nextClientItems : mockClientItems}
      staffItems={mockStaffItems} onSuccess={onSuccess} onClose={onClose}/>;
  }

  function expectNextCaseDefaults() {
    expect(screen.getByLabelText('客戶收款（入帳）')).toBeChecked();
    expect(screen.getByLabelText('永豐銀行')).toBeChecked();
    expect(screen.getByLabelText('沖銷對象／期款')).toHaveValue('client-obligation:CASE-B:deposit');
    expect(screen.getByLabelText('補登金額 (NT$)')).toHaveValue(22000);
    expect(screen.getByLabelText('備註說明（選填）')).toHaveValue('');
    expect(screen.getByLabelText('核銷方式')).toHaveValue('exact');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.getByRole('button',{name:'確認補登並自動銷帳'})).toBeEnabled();
  }

  it('resets the draft and rejection on case changes, then saves only the next case', async () => {
    vi.mocked(financeAccountingClient.manualSupplement)
      .mockRejectedValueOnce(new ApiHttpError(422,'blocked','請核對原款項'))
      .mockResolvedValueOnce(nextCase);
    const {rerender} = render(caseView('115001'));
    fireEvent.click(screen.getByLabelText('台新銀行'));
    fireEvent.click(screen.getByLabelText('月嫂薪資（出款）'));
    fireEvent.change(screen.getByLabelText('補登金額 (NT$)'), {target:{value:'1234'}});
    fireEvent.change(screen.getByLabelText('備註說明（選填）'), {target:{value:'前案備註'}});
    fireEvent.change(screen.getByLabelText('核銷方式'), {target:{value:'partial'}});
    fireEvent.click(screen.getByRole('button',{name:'確認補登並自動銷帳'}));
    await screen.findByText('請核對原款項');
    rerender(caseView('CASE-B'));
    expectNextCaseDefaults();
    fireEvent.click(screen.getByRole('button',{name:'確認補登並自動銷帳'}));
    await waitFor(() => expect(onSuccess).toHaveBeenCalledWith(nextCase));
    expect(financeAccountingClient.manualSupplement).toHaveBeenLastCalledWith('CASE-B', expect.objectContaining({
      bank: 'sinopac', direction: 'client_receipt', target_item: 'client-obligation:CASE-B:deposit',
      amount_ntd: 22000, reason: null, settlement_mode: 'exact',
    }), expect.stringMatching(/^manual-supp-CASE-B-/));
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('does not retry a prior case’s unknown operation as a new case', async () => {
    vi.mocked(financeAccountingClient.manualSupplement).mockRejectedValueOnce(new ApiNetworkError())
      .mockResolvedValueOnce(nextCase);
    const {rerender} = render(caseView('115001'));
    fireEvent.click(screen.getByRole('button',{name:'確認補登並自動銷帳'}));
    await screen.findByRole('button',{name:'原樣重送並查詢結果'});
    const original = vi.mocked(financeAccountingClient.manualSupplement).mock.calls[0];
    rerender(caseView('CASE-B'));
    expectNextCaseDefaults();
    fireEvent.click(screen.getByRole('button',{name:'確認補登並自動銷帳'}));
    await waitFor(() => expect(onSuccess).toHaveBeenCalledWith(nextCase));
    expect(financeAccountingClient.manualSupplement).toHaveBeenCalledTimes(2);
    const next = vi.mocked(financeAccountingClient.manualSupplement).mock.calls[1];
    expect(next[0]).toBe('CASE-B');
    expect(next[1].target_item).toBe('client-obligation:CASE-B:deposit');
    expect(next[2]).not.toBe(original[2]);
  });

  it.each(['success', 'error'])('ignores a delayed prior case %s after the case changes', async outcome => {
    let finish!: () => void;
    vi.mocked(financeAccountingClient.manualSupplement).mockImplementationOnce(() => new Promise((resolve, reject) => {
      finish = () => outcome === 'success' ? resolve({case_no:'115001'} as CaseAccounting) : reject(new ApiNetworkError());
    }));
    const {rerender} = render(caseView('115001'));
    fireEvent.click(screen.getByRole('button',{name:'確認補登並自動銷帳'}));
    rerender(caseView('CASE-B'));
    expectNextCaseDefaults();
    fireEvent.change(screen.getByLabelText('備註說明（選填）'), {target:{value:'新案備註'}});
    await act(async () => finish());
    expect(screen.getByLabelText('備註說明（選填）')).toHaveValue('新案備註');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('allows correcting input after a confirmed rejection', async () => {
    vi.mocked(financeAccountingClient.manualSupplement).mockRejectedValueOnce(new ApiHttpError(422,'blocked','請核對原款項'));
    render(<CaseManualSupplementWorkbench caseNo="115001" clientItems={mockClientItems} staffItems={mockStaffItems} onSuccess={onSuccess} onClose={onClose}/>);
    fireEvent.click(screen.getByRole('button',{name:'確認補登並自動銷帳'}));
    await screen.findByText('請核對原款項');
    expect(screen.getByLabelText('補登金額 (NT$)')).not.toBeDisabled();
    expect(onSuccess).not.toHaveBeenCalled();
  });
});
