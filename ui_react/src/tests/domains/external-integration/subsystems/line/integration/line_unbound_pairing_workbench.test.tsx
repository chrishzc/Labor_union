import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { LineIdentityClientError } from '../../../../../../api/line_identity/line_identity_errors';
import { LineUnboundPairingWorkbench } from '../../../../../../components/LineUnboundPairingWorkbench';

describe('LINE 手動歸戶工作台', () => {
  it('遮罩敏感識別值，並要求核對兩側資料後才允許配對', async () => {
    const pairProvisionalRegistration = vi.fn().mockResolvedValue({
      case_no: 'CASE-101',
      client_id: 7,
      client_name: '王小美',
      line_user_id: 'U1234567890abcdef',
      status: 'bound',
    });
    const client = {
      listUnboundCandidates: vi.fn().mockResolvedValue({
        orders: [{
          case_no: 'CASE-101',
          client_id: 7,
          client_name: '王小美',
          client_phone: '0912345678',
          start_date: null,
          status: 'active',
        }],
        provisional_registrations: [{
          registration_id: 31,
          name: '王小美',
          phone: '0912345678',
          line_user_id: 'U1234567890abcdef',
          client_id: null,
          submitted_at: '2026-09-09T09:00:00+08:00',
        }],
      }),
      pairProvisionalRegistration,
    };

    render(<LineUnboundPairingWorkbench client={client} />);

    await screen.findByText('CASE-101');
    expect(screen.queryByText('0912345678')).not.toBeInTheDocument();
    expect(screen.getAllByText('09••••678')).toHaveLength(2);

    const orderTable = screen.getByRole('table', { name: '尚未綁定 LINE 的訂單' });
    const provisionalTable = screen.getByRole('table', { name: '待配對的 LINE 產婦登記' });
    fireEvent.click(within(orderTable).getByRole('button', { name: '選取' }));
    fireEvent.click(within(provisionalTable).getByRole('button', { name: '選取' }));

    expect(screen.getByText('U123••••••cdef')).toBeInTheDocument();
    const submit = screen.getByRole('button', { name: '手動配對並綁定' });
    expect(pairProvisionalRegistration).not.toHaveBeenCalled();
    expect(screen.queryByRole('checkbox', { name: /我已核對兩側姓名/ })).not.toBeInTheDocument();
    expect(submit).toBeEnabled();
    fireEvent.click(submit);

    await waitFor(() => expect(pairProvisionalRegistration).toHaveBeenCalledTimes(1));
    expect(pairProvisionalRegistration).toHaveBeenCalledWith(expect.objectContaining({
      provisional_registration_id: 31,
      target_case_no: 'CASE-101',
    }));
  });
});

const candidates = {
  orders: [{ case_no: 'CASE-101', client_id: 7, client_name: '測試客戶', client_phone: '0900000000', start_date: null, status: 'active' }],
  provisional_registrations: [{ registration_id: 31, name: '測試登記', phone: '0900000000', line_user_id: 'U0000000000000000', client_id: null, submitted_at: null }],
};
const success = { case_no: 'CASE-101', client_id: 7, client_name: '測試客戶', line_user_id: 'U0000000000000000', status: 'bound' };

async function selectPair() {
  await screen.findByText('CASE-101');
  fireEvent.click(within(screen.getByRole('table', { name: '尚未綁定 LINE 的訂單' })).getByRole('button', { name: '選取' }));
  fireEvent.click(within(screen.getByRole('table', { name: '待配對的 LINE 產婦登記' })).getByRole('button', { name: '選取' }));
  return screen.getByRole('button', { name: '手動配對並綁定' });
}

describe('配對請求生命週期', () => {
  it('同一批次連點送出只會呼叫一次配對', async () => {
    let resolve!: (value: typeof success) => void;
    const pairProvisionalRegistration = vi.fn().mockImplementation(() => new Promise<typeof success>((done) => { resolve = done; }));
    render(<LineUnboundPairingWorkbench client={{ listUnboundCandidates: vi.fn().mockResolvedValue(candidates), pairProvisionalRegistration }} />);
    const submit = await selectPair();
    act(() => { submit.click(); submit.click(); });
    expect(pairProvisionalRegistration).toHaveBeenCalledTimes(1);
    await act(async () => { resolve(success); });
  });

  it('逾時後保留配對請求的兩個識別碼，明確拒絕後才建立新鍵', async () => {
    const pairProvisionalRegistration = vi.fn()
      .mockRejectedValueOnce(new LineIdentityClientError('TIMEOUT', '逾時', { outcomeUnknown: true }))
      .mockRejectedValueOnce(new LineIdentityClientError('REQUEST_INVALID', '明確拒絕', { status: 422 }))
      .mockResolvedValueOnce(success);
    render(<LineUnboundPairingWorkbench client={{ listUnboundCandidates: vi.fn().mockResolvedValue(candidates), pairProvisionalRegistration }} />);
    fireEvent.click(await selectPair());
    await screen.findByText('逾時');
    fireEvent.click(screen.getByRole('button', { name: '手動配對並綁定' }));
    await screen.findByText('明確拒絕');
    expect(pairProvisionalRegistration.mock.calls[1][0]).toEqual(pairProvisionalRegistration.mock.calls[0][0]);
    fireEvent.click(screen.getByRole('button', { name: '手動配對並綁定' }));
    await screen.findByText(/配對成功/);
    expect(pairProvisionalRegistration.mock.calls[2][0].idempotency_key).not.toEqual(pairProvisionalRegistration.mock.calls[0][0].idempotency_key);
    expect(pairProvisionalRegistration.mock.calls[2][0].correlation_id).not.toEqual(pairProvisionalRegistration.mock.calls[0][0].correlation_id);
  });

  it.each([
    { status: 409, retryable: true },
    { status: 408 },
    { status: 429 },
    { status: 409, outcomeUnknown: true },
  ])('非確定拒絕 $status 保留原配對識別碼', async (options) => {
    const pairProvisionalRegistration = vi.fn()
      .mockRejectedValueOnce(new LineIdentityClientError('BACKEND_REJECTED', '請求暫未確認', options))
      .mockResolvedValueOnce(success);
    render(<LineUnboundPairingWorkbench client={{ listUnboundCandidates: vi.fn().mockResolvedValue(candidates), pairProvisionalRegistration }} />);
    fireEvent.click(await selectPair());
    await screen.findByText('請求暫未確認');
    fireEvent.click(screen.getByRole('button', { name: '手動配對並綁定' }));
    await screen.findByText(/配對成功/);
    expect(pairProvisionalRegistration.mock.calls[1][0]).toEqual(pairProvisionalRegistration.mock.calls[0][0]);
  });

  it('刷新後清除不再存在的候選，禁止送出舊選取', async () => {
    const pairProvisionalRegistration = vi.fn();
    const listUnboundCandidates = vi.fn().mockResolvedValueOnce(candidates).mockResolvedValueOnce({ orders: [], provisional_registrations: [] });
    render(<LineUnboundPairingWorkbench client={{ listUnboundCandidates, pairProvisionalRegistration }} />);
    await selectPair();
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));
    await screen.findByText(/目前沒有未綁定訂單/);
    expect(screen.queryAllByText(/已選取：/)).toHaveLength(0);
    expect(screen.queryByRole('button', { name: '手動配對並綁定' })).not.toBeInTheDocument();
    expect(pairProvisionalRegistration).not.toHaveBeenCalled();
  });

  it('未知結果時保持原備註，選取切換後才解除並建立新配對意圖', async () => {
    const pairProvisionalRegistration = vi.fn()
      .mockRejectedValueOnce(new LineIdentityClientError('TIMEOUT', '逾時', { outcomeUnknown: true }))
      .mockResolvedValueOnce(success);
    render(<LineUnboundPairingWorkbench client={{ listUnboundCandidates: vi.fn().mockResolvedValue(candidates), pairProvisionalRegistration }} />);
    const submit = await selectPair();
    const reason = screen.getByLabelText('配對審核原因備註（選填）');
    fireEvent.change(reason, { target: { value: '原始配對備註' } });
    fireEvent.click(submit);
    await screen.findByText('逾時');
    expect(reason).toBeDisabled();
    const orderTable = screen.getByRole('table', { name: '尚未綁定 LINE 的訂單' });
    fireEvent.click(within(orderTable).getByRole('button', { name: '取消' }));
    fireEvent.click(within(orderTable).getByRole('button', { name: '選取' }));
    const newReason = screen.getByLabelText('配對審核原因備註（選填）');
    expect(newReason).toBeEnabled();
    fireEvent.change(newReason, { target: { value: '新配對備註' } });
    fireEvent.click(screen.getByRole('button', { name: '手動配對並綁定' }));
    await screen.findByText(/配對成功/);
    expect(pairProvisionalRegistration.mock.calls[1][0].reason).toBe('新配對備註');
    expect(pairProvisionalRegistration.mock.calls[1][0].idempotency_key).not.toBe(pairProvisionalRegistration.mock.calls[0][0].idempotency_key);
    expect(pairProvisionalRegistration.mock.calls[1][0].correlation_id).not.toBe(pairProvisionalRegistration.mock.calls[0][0].correlation_id);
  });

  it('只接受最新查詢結果，舊回件不會恢復已失效選取', async () => {
    let resolveOld!: (value: typeof candidates) => void;
    let resolveLatest!: (value: typeof candidates) => void;
    const listUnboundCandidates = vi.fn()
      .mockResolvedValueOnce(candidates)
      .mockImplementationOnce(() => new Promise<typeof candidates>((done) => { resolveOld = done; }))
      .mockImplementationOnce(() => new Promise<typeof candidates>((done) => { resolveLatest = done; }));
    const pairProvisionalRegistration = vi.fn();
    render(<LineUnboundPairingWorkbench client={{ listUnboundCandidates, pairProvisionalRegistration }} />);
    await selectPair();
    const refresh = screen.getByRole('button', { name: '重新整理' });
    act(() => { refresh.click(); refresh.click(); });
    expect(listUnboundCandidates).toHaveBeenCalledTimes(3);
    expect(listUnboundCandidates.mock.calls[1][0].signal.aborted).toBe(true);
    await act(async () => { resolveLatest({ orders: candidates.orders, provisional_registrations: [] }); });
    expect(screen.getByText('已選取：CASE-101')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '手動配對並綁定' })).not.toBeInTheDocument();
    await act(async () => { resolveOld(candidates); });
    expect(screen.getByText(/目前沒有狀態 C 待配對產婦/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '手動配對並綁定' })).not.toBeInTheDocument();
  });

});
