import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrderControlledReopenPanel } from '../components/OrderControlledReopenPanel';
import { orderMutationFlowStore } from '../adapters/orders/order_mutation_flow_store';
import { ApiHttpError } from '../api/shared/typed_errors';
import { OrderMutationConflictError } from '../api/orders/order_mutation_errors';
import type { OrderReopenPreviewView, OrderReopenReceiptView } from '../api/orders/order_mutation_schemas';

const mocks = vi.hoisted(() => ({ preview: vi.fn(), apply: vi.fn(), detail: vi.fn() }));
vi.mock('../api/orders/order_mutation_client', () => ({ ordersMutationClient: { previewReopen: mocks.preview, applyReopen: mocks.apply } }));
vi.mock('../api/orders/order_query_client', () => ({ ordersQueryClient: { getOrderDetail: mocks.detail } }));
const CASE = 'CASE-BETA-REOPEN'; const fingerprint = 'b'.repeat(64);
function preview(caseNo = CASE): OrderReopenPreviewView {
  return { case_no: caseNo, order_version: 3, client_finance_version: 5, payroll_version: 6, cancellation_event_id: 31,
    before_status: '訂單取消', after_status: '訂單成立', requires_fresh_scheduling_preview: true,
    restored_assignment_ids: [], restored_schedule_ids: [], restored_lock_ids: [], preview_fingerprint: fingerprint };
}
function receipt(): OrderReopenReceiptView {
  return { case_no: CASE, order_version: 4, lifecycle_status: '訂單成立', cancellation_event_id: 31,
    requires_fresh_scheduling_preview: true, preview_fingerprint: fingerprint };
}
async function check() {
  fireEvent.change(screen.getByLabelText('重開原因（選填）'), { target: { value: '客戶重新確認服務需求。' } });
}

describe('Beta 沿用正式受控重開狀態機', () => {
  beforeEach(() => {
    orderMutationFlowStore.clearAll(); Object.values(mocks).forEach((mock) => mock.mockReset());
    mocks.preview.mockResolvedValue(preview()); mocks.apply.mockResolvedValue(receipt());
    mocks.detail.mockResolvedValue({ case_no: CASE, order_status: '訂單成立' });
  });

  it('三版本／fingerprint／原因沿用既有 flow，讀取正式案件之後才通知父頁', async () => {
    const onObserved = vi.fn(); render(<OrderControlledReopenPanel caseNo={CASE} onObserved={onObserved} />);
    await check(); fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await screen.findByText('訂單已重開為「訂單成立」。請重新確認服務日期與排班。');
    expect(mocks.apply).toHaveBeenCalledWith(CASE, {
      expected_order_version: 3, expected_client_finance_version: 5, expected_payroll_version: 6,
      preview_fingerprint: fingerprint, reason: '客戶重新確認服務需求。',
    }, { idempotencyKey: expect.any(String) });
    expect(mocks.detail).toHaveBeenCalledWith(CASE); expect(onObserved).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/原指派、排班及檔期鎖不會恢復/)).toBeInTheDocument();
  });

  it('已觀察重開成功時不允許再開始一筆操作', async () => {
    render(<OrderControlledReopenPanel caseNo={CASE} />);
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await screen.findByText(/訂單已重開為/);
    expect(screen.getByLabelText('重開原因（選填）')).toBeDisabled();
    const button = screen.getByRole('button', { name: '重開訂單' });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(mocks.preview).toHaveBeenCalledOnce();
    expect(mocks.apply).toHaveBeenCalledOnce();
  });

  it('切換案件取消舊預覽且清空原因，遲到成功不提交舊案並可回案重試', async () => {
    let resolvePreview!: (value: OrderReopenPreviewView) => void;
    mocks.preview.mockImplementationOnce(() => new Promise(resolve => { resolvePreview = resolve; }));
    const onObserved = vi.fn();
    const view = render(<OrderControlledReopenPanel caseNo={CASE} onObserved={onObserved} />);
    await check();
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    const signal = mocks.preview.mock.calls[0][1].signal as AbortSignal;
    view.rerender(<OrderControlledReopenPanel caseNo="OTHER" onObserved={onObserved} />);
    expect(signal.aborted).toBe(true);
    expect(screen.getByLabelText('重開原因（選填）')).toHaveValue('');
    await act(async () => resolvePreview(preview()));
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(onObserved).not.toHaveBeenCalled();
    view.rerender(<OrderControlledReopenPanel caseNo={CASE} onObserved={onObserved} />);
    expect(screen.getByRole('button', { name: '重開訂單' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await screen.findByText(/訂單已重開為/);
    expect(mocks.apply.mock.calls[0][1].reason).toBe('');
  });

  it('切換案件不呈現前案錯誤或原因', async () => {
    mocks.preview.mockRejectedValueOnce(new Error('前案預覽失敗'));
    const view = render(<OrderControlledReopenPanel caseNo={CASE} />);
    await check();
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await screen.findByText('前案預覽失敗');
    view.rerender(<OrderControlledReopenPanel caseNo="OTHER" />);
    expect(screen.getByLabelText('重開原因（選填）')).toHaveValue('');
    expect(screen.queryByText('前案預覽失敗')).not.toBeInTheDocument();
  });

  it.each(['success', 'failure'] as const)('切換案件後仍核對前案 mutation，但遲到 %s 不通知新案或污染其錯誤', async outcome => {
    let resolveApply!: (value: OrderReopenReceiptView) => void;
    let rejectApply!: (error: Error) => void;
    mocks.apply.mockImplementationOnce(() => new Promise((resolve, reject) => {
      resolveApply = resolve;
      rejectApply = reject;
    }));
    const onObserved = vi.fn();
    const onBusyChange = vi.fn();
    const view = render(<OrderControlledReopenPanel caseNo={CASE} onObserved={onObserved} onBusyChange={onBusyChange} />);
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledOnce());
    view.rerender(<OrderControlledReopenPanel caseNo="OTHER" onObserved={onObserved} onBusyChange={onBusyChange} />);
    onBusyChange.mockClear();
    await act(async () => {
      if (outcome === 'success') resolveApply(receipt());
      else rejectApply(new ApiHttpError(503, 'unavailable', '前案結果未知', true));
    });
    expect(onObserved).not.toHaveBeenCalled();
    expect(onBusyChange).not.toHaveBeenCalled();
    expect(screen.queryByText('前案結果未知')).not.toBeInTheDocument();
    expect(orderMutationFlowStore.getReopenDraft(CASE)?.status).toBe(outcome === 'success' ? 'observed' : 'outcome_unknown');
    expect(orderMutationFlowStore.getReopenDraft('OTHER')).toBeUndefined();
  });

  it('accepts an empty reason while refusing restored roots from the backend calculation', async () => {
    render(<OrderControlledReopenPanel caseNo={CASE} />);
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await screen.findByText(/訂單已重開為/);
    expect(mocks.apply.mock.calls[0][1].reason).toBe('');
    act(() => orderMutationFlowStore.clearAll()); mocks.apply.mockClear();
    mocks.preview.mockResolvedValue({ ...preview(), restored_assignment_ids: [17] });
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await screen.findByText('伺服器返回非空的 restored 列表，拒絕重開操作');
    expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('預覽案件錯配不能套用', async () => {
    mocks.preview.mockResolvedValue({ ...preview(), case_no: 'OTHER' });
    render(<OrderControlledReopenPanel caseNo={CASE} />); await check();
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await screen.findByText('重開檢查結果與本案不符。');
    expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('outcome unknown 鎖住草稿，使用同 key 與 payload 重試', async () => {
    mocks.apply.mockRejectedValueOnce(new ApiHttpError(503, 'unavailable', '暫時無法確認', true));
    const onBusyChange = vi.fn(); render(<OrderControlledReopenPanel caseNo={CASE} onBusyChange={onBusyChange} />);
    await check(); fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    const retry = await screen.findByRole('button', { name: '重試重開' });
    expect(screen.getByLabelText('重開原因（選填）')).toBeDisabled();
    expect(screen.getByRole('button', { name: '重開訂單' })).toBeDisabled();
    fireEvent.click(retry); await screen.findByText(/訂單已重開為/);
    expect(mocks.apply.mock.calls[1]).toEqual(mocks.apply.mock.calls[0]);
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });

  it('receipt 後回讀失敗，恢復只重試觀察、不重開第二次', async () => {
    mocks.detail.mockRejectedValueOnce(new Error('readback unavailable')).mockResolvedValue({ case_no: CASE, order_status: '訂單成立' });
    const onObserved = vi.fn(); const view = render(<OrderControlledReopenPanel caseNo={CASE} onObserved={onObserved} />);
    await check(); fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    const retry = await screen.findByRole('button', { name: '查詢重開結果' });
    view.rerender(<OrderControlledReopenPanel caseNo={CASE} startDisabled onObserved={onObserved} />);
    expect(screen.getByRole('button', { name: '重開訂單' })).toBeDisabled();
    expect(retry).toBeEnabled();
    expect(onObserved).not.toHaveBeenCalled(); fireEvent.click(retry);
    await screen.findByText(/訂單已重開為/);
    expect(mocks.apply).toHaveBeenCalledTimes(1); expect(onObserved).toHaveBeenCalledTimes(1);
  });

  it('外層仍在處理其他操作時不能開始重開，解鎖後沿用原正式流程', async () => {
    const view = render(<OrderControlledReopenPanel caseNo={CASE} startDisabled />);
    expect(screen.getByLabelText('重開原因（選填）')).toBeDisabled();
    const start = screen.getByRole('button', { name: '重開訂單' });
    expect(start).toBeDisabled(); fireEvent.click(start);
    expect(mocks.preview).not.toHaveBeenCalled(); expect(mocks.apply).not.toHaveBeenCalled();
    view.rerender(<OrderControlledReopenPanel caseNo={CASE} startDisabled={false} />);
    fireEvent.click(start);
    await screen.findByText(/訂單已重開為/);
    expect(mocks.preview).toHaveBeenCalledOnce(); expect(mocks.apply).toHaveBeenCalledOnce();
  });

  it('正式回讀狀態不同不冒充完成，保留 receipt', async () => {
    mocks.detail.mockResolvedValue({ case_no: CASE, order_status: '訂單取消' });
    const onObserved = vi.fn(); render(<OrderControlledReopenPanel caseNo={CASE} onObserved={onObserved} />);
    await check(); fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await screen.findByRole('button', { name: '查詢重開結果' });
    expect(orderMutationFlowStore.getReopenDraft(CASE)?.receiptView).toEqual(receipt());
    expect(onObserved).not.toHaveBeenCalled();
  });

  it('stale conflict 由既有 flow 使 preview 失效，不再提供 Apply', async () => {
    mocks.apply.mockRejectedValue(new OrderMutationConflictError({ code: 'stale_preview', message: '預覽過期' }));
    render(<OrderControlledReopenPanel caseNo={CASE} />); await check();
    fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    await waitFor(() => expect(orderMutationFlowStore.getReopenDraft(CASE)?.status).toBe('stale'));
    expect(screen.queryByRole('button', { name: '重試重開' })).not.toBeInTheDocument();
    expect(mocks.apply).toHaveBeenCalledTimes(1);
  });

  it('receipt fingerprint 不同時連 observation retry 都不可將它視為成功', async () => {
    mocks.apply.mockResolvedValue({ ...receipt(), preview_fingerprint: 'f'.repeat(64) });
    const onObserved = vi.fn(); render(<OrderControlledReopenPanel caseNo={CASE} onObserved={onObserved} />);
    await check(); fireEvent.click(screen.getByRole('button', { name: '重開訂單' }));
    const retry = await screen.findByRole('button', { name: '查詢重開結果' });
    fireEvent.click(retry);
    await screen.findByText('重開結果與本案或本次檢查不符。');
    expect(mocks.detail).not.toHaveBeenCalled();
    expect(mocks.apply).toHaveBeenCalledTimes(1);
    expect(onObserved).not.toHaveBeenCalled();
  });
});
