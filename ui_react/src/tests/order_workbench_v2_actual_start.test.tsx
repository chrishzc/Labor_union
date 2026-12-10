import { orderMutationFlowStore } from '../adapters/orders/order_mutation_flow_store';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrderActualStartPanel } from '../components/OrderActualStartPanel';
import { ApiHttpError } from '../api/shared/typed_errors';
import { OrderMutationValidationError } from '../api/orders/order_mutation_errors';
import type { ActualStart } from '../api/orders/order_query_schemas';
import type { ActualStartReceipt } from '../api/orders/order_actual_start_client';
const mocks = vi.hoisted(() => ({ query: vi.fn(), preview: vi.fn(), apply: vi.fn() }));
vi.mock('../api/orders/order_query_client', () => ({ ordersQueryClient: { getActualStart: mocks.query } }));
vi.mock('../api/orders/order_actual_start_client', () => ({ orderActualStartClient: { preview: mocks.preview, apply: mocks.apply } }));
const CASE = 'CASE-BETA-START';
const fingerprint = 'a'.repeat(64);
let facts: ActualStart;
function query(): ActualStart {
  return { case_no: CASE, current_actual_start_date: null, planned_start_date: '2026-09-01', service_data_locked: false,
    order_version: 2, scheduling_version: 3, scheduling_generation: 1, client_finance_version: 4, payroll_version: 5,
    has_formal_assignments: true };
}
// Component doubles; existing typed-client tests own HTTP/schema validation.
function preview(requestedDate = '2026-09-02') {
  return { operation: 'reschedule' as const, before_actual_start_date: null, after_actual_start_date: '2026-09-02', actual_end_date: '2026-09-03',
    order_version: 2, scheduling_version: 3, scheduling_generation: 1,
    actual_start: { case_no: CASE, new_actual_start_date: requestedDate, official_service_dates: ['2026-09-02', '2026-09-03'] },
    scheduling: { assignments: [{ candidate_key: 'new:1', staff_id: 7, assigned_start_date: '2026-09-02',
      assigned_end_date: '2026-09-03', service_dates: ['2026-09-02', '2026-09-03'] }] },
    lifecycle_impact: { before_status: '訂單成立', after_status: '服務中' }, preview_fingerprint: fingerprint };
}
function receipt(): ActualStartReceipt {
  return { operation: 'reschedule', case_no: CASE, order_version: 3, scheduling_version: 4, scheduling_generation: 2,
    lifecycle_status: '服務中', service_data_lock_formed: false, cancelled_assignment_ids: [], created_assignment_keys: ['new:1'],
    official_service_day_count: 2, official_service_hours: 16, preview_fingerprint: fingerprint };
}
function commitFacts() { facts = { ...facts, current_actual_start_date: '2026-09-02', order_version: 3, scheduling_version: 4 }; }
async function open() {
  fireEvent.click(screen.getByRole('button', { name: '讀取實際開始日' }));
  await screen.findByLabelText('更正實際開始日期');
}
async function save(confirmPreview = true, requestedDate = '2026-09-02') {
  fireEvent.change(screen.getByLabelText('更正實際開始日期'), { target: { value: requestedDate } });
  const button = screen.getByRole('button', { name: '預覽日期與逐段排班' });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  if (confirmPreview) {
    await waitFor(() => expect(screen.queryByRole('button', { name: '確認調整開始日與排班' })
      ?? screen.queryByRole('alert')).not.toBeNull());
    const apply = screen.queryByRole('button', { name: '確認調整開始日與排班' });
    if (apply) fireEvent.click(apply);
  }
}

describe('Beta 實際開始日正式操作', () => {
  beforeEach(() => {
    orderMutationFlowStore.clearAll();
    Object.values(mocks).forEach((mock) => mock.mockReset()); facts = query();
    mocks.query.mockImplementation(async () => structuredClone(facts));
    mocks.preview.mockResolvedValue(preview());
    mocks.apply.mockImplementation(async () => { commitFacts(); return receipt(); });
  });

  it('輸入排休日後預覽正式首日，以原輸入確認並讀回正式首日', async () => {
    let finishPreview!: (value: ReturnType<typeof preview>) => void;
    mocks.preview.mockImplementation(() => new Promise<ReturnType<typeof preview>>((resolve) => { finishPreview = resolve; }));
    const onObserved = vi.fn(); render(<OrderActualStartPanel caseNo={CASE} onObserved={onObserved} />);
    await open(); await save(false, '2026-09-01');
    expect(mocks.preview).toHaveBeenCalledWith(CASE, { new_actual_start_date: '2026-09-01' });
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '預覽日期與逐段排班' })).toBeDisabled();
    expect(onObserved).not.toHaveBeenCalled();
    await act(async () => { finishPreview(preview('2026-09-01')); });
    expect(screen.getByText('實際開始：未確認 → 2026-09-02')).toBeInTheDocument();
    const calendar = within(screen.getByRole('group', { name: '服務日期月曆' }));
    expect(calendar.getByRole('button', { name: '服務日期 2026-09-02', pressed: true })).toBeEnabled();
    expect(calendar.getByRole('button', { name: '服務日期 2026-09-03', pressed: true })).toBeEnabled();
    expect(calendar.getByRole('button', { name: '服務日期 2026-09-04', pressed: false })).toBeEnabled();
    expect(screen.queryByText(/2026-09-02、2026-09-03/)).not.toBeInTheDocument();
    expect(mocks.apply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '確認調整開始日與排班' }));
    await screen.findByText('實際開始日已完成正式回讀：2026-09-02');
    expect(mocks.apply).toHaveBeenCalledTimes(1);
    expect(mocks.apply).toHaveBeenCalledWith(CASE, {
      operation: 'reschedule', new_actual_start_date: '2026-09-01', expected_order_version: 2, expected_scheduling_version: 3,
      preview_fingerprint: fingerprint, reason: '',
    }, { idempotencyKey: expect.any(String) });
    expect(mocks.query).toHaveBeenCalledTimes(2);
    expect(onObserved).toHaveBeenCalledTimes(1);
    expect(onObserved).toHaveBeenCalledWith('reschedule');
  });

  it('可把排滿的班移到下個月週六，重新預覽後才送出所選日期', async () => {
    const initial = preview();
    const dates = ['2026-09-02', '2026-10-03'];
    const editedFingerprint = 'b'.repeat(64);
    mocks.preview.mockResolvedValueOnce(initial).mockResolvedValueOnce({
      ...initial, actual_end_date: dates[1], preview_fingerprint: editedFingerprint,
      scheduling: { assignments: [{ ...initial.scheduling.assignments[0], service_dates: dates }] },
    });
    mocks.apply.mockImplementation(async () => {
      commitFacts();
      return { ...receipt(), preview_fingerprint: editedFingerprint };
    });
    render(<OrderActualStartPanel caseNo={CASE} />);
    await open(); await save(false);
    await screen.findByRole('button', { name: '服務日期 2026-09-03' });
    fireEvent.click(screen.getByRole('button', { name: '下一個月' }));
    const saturday = screen.getByRole('button', { name: '服務日期 2026-10-03' });
    expect(saturday).toBeEnabled();
    fireEvent.click(saturday);
    expect(screen.getByRole('button', { name: '重新預覽調整後的排班' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '確認調整開始日與排班' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '上一個月' }));
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-09-03' }));
    fireEvent.click(screen.getByRole('button', { name: '重新預覽調整後的排班' }));
    await screen.findByText(/正式結束：2026-10-03/);
    expect(mocks.preview).toHaveBeenLastCalledWith(CASE, {
      new_actual_start_date: '2026-09-02', selected_service_dates: dates,
    });
    expect(mocks.apply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '確認調整開始日與排班' }));
    await screen.findByText('實際開始日已完成正式回讀：2026-09-02');
    expect(mocks.apply).toHaveBeenCalledWith(CASE, expect.objectContaining({
      selected_service_dates: dates, preview_fingerprint: editedFingerprint,
    }), expect.anything());
  });

  it('service_data_locked 不能改日期或送出', async () => {
    facts.service_data_locked = true;
    render(<OrderActualStartPanel caseNo={CASE} />); await open();
    expect(screen.getByLabelText('更正實際開始日期')).toBeDisabled();
    expect(screen.getByRole('button', { name: '預覽日期與逐段排班' })).toBeDisabled();
    expect(mocks.preview).not.toHaveBeenCalled(); expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('內部檢查候選的案件識別不同即停止，不呼叫 Apply', async () => {
    mocks.preview.mockResolvedValue({ ...preview(), actual_start: { case_no: 'OTHER', official_service_dates: [] } });
    render(<OrderActualStartPanel caseNo={CASE} />); await open();
    fireEvent.change(screen.getByLabelText('更正實際開始日期'), { target: { value: '2026-09-02' } });
    fireEvent.click(screen.getByRole('button', { name: '預覽日期與逐段排班' }));
    await screen.findByText('實際開始日預覽識別資訊不一致。'); expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('422 會顯示後端驗證代碼，不再只顯示通用訊息', async () => {
    mocks.preview.mockRejectedValue(new OrderMutationValidationError({
      code: 'request_validation_error',
      message: '請求欄位不符合契約',
      fieldErrors: [{
        field: 'body.expected_scheduling_version',
        code: 'missing',
        message: '欄位格式不符合契約',
      }],
    }));
    render(<OrderActualStartPanel caseNo={CASE} />); await open(); await save();

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('請求欄位不符合契約');
    expect(alert).toHaveTextContent('request_validation_error');
    expect(alert).toHaveTextContent('body.expected_scheduling_version：欄位格式不符合契約');
    expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('409 清除預覽，不以其他版本重送', async () => {
    mocks.apply.mockRejectedValue(new ApiHttpError(409, 'stale_preview', '版本過期'));
    render(<OrderActualStartPanel caseNo={CASE} />); await open(); await save();
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('實際開始日未通過檢查，請重新讀取並預覽：版本過期');
    expect(alert).toHaveTextContent('stale_preview');
    expect(screen.queryByLabelText('更正實際開始日期')).not.toBeInTheDocument();
    expect(mocks.apply).toHaveBeenCalledTimes(1);
  });

  it('receipt 與 readback 日期或版本不一致，不宣稱完成', async () => {
    mocks.apply.mockResolvedValue(receipt());
    const onObserved = vi.fn(); render(<OrderActualStartPanel caseNo={CASE} onObserved={onObserved} />);
    await open(); await save();
    await screen.findByRole('button', { name: '只重新讀取實際開始日結果' });
    expect(onObserved).not.toHaveBeenCalled(); expect(mocks.apply).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('實際開始日已完成正式回讀：2026-09-02')).not.toBeInTheDocument();
    commitFacts();
    fireEvent.click(screen.getByRole('button', { name: '只重新讀取實際開始日結果' }));
    await screen.findByText('實際開始日已完成正式回讀：2026-09-02');
    expect(onObserved).toHaveBeenCalledTimes(1);
    expect(mocks.apply).toHaveBeenCalledTimes(1);
  });

  it('重複點擊只寫一次，卸載後晚回讀不通知其他畫面', async () => {
    let finish!: (value: ActualStartReceipt) => void;
    mocks.apply.mockImplementation(() => new Promise<ActualStartReceipt>((resolve) => { finish = resolve; }));
    const onObserved = vi.fn(); const view = render(<OrderActualStartPanel caseNo={CASE} onObserved={onObserved} />);
    await open();
    fireEvent.change(screen.getByLabelText('更正實際開始日期'), { target: { value: '2026-09-02' } });
    const button = screen.getByRole('button', { name: '預覽日期與逐段排班' }); fireEvent.click(button); fireEvent.click(button);
    const applyButton = await screen.findByRole('button', { name: '確認調整開始日與排班' });
    fireEvent.click(applyButton); fireEvent.click(applyButton);
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledTimes(1));
    expect(mocks.preview).toHaveBeenCalledTimes(1);
    expect(button).toBeDisabled();
    view.unmount(); commitFacts(); await act(async () => { finish(receipt()); });
    expect(onObserved).not.toHaveBeenCalled();
  });

  it('送出前編輯不寫入，儲存時使用最新日期及選填原因', async () => {
    render(<OrderActualStartPanel caseNo={CASE} />); await open();
    fireEvent.change(screen.getByLabelText('更正實際開始日期'), { target: { value: '2026-09-02' } });
    fireEvent.change(screen.getByLabelText('更正實際開始日期'), { target: { value: '2026-09-04' } });
    fireEvent.change(screen.getByLabelText('原因（選填）'), { target: { value: '  客戶確認日期  ' } });
    expect(mocks.preview).not.toHaveBeenCalled();
    expect(mocks.apply).not.toHaveBeenCalled();
    const candidate = preview('2026-09-04');
    candidate.after_actual_start_date = '2026-09-04';
    candidate.actual_end_date = '2026-09-05';
    candidate.actual_start.official_service_dates = ['2026-09-04', '2026-09-05'];
    candidate.scheduling.assignments[0] = {
      ...candidate.scheduling.assignments[0], assigned_start_date: '2026-09-04',
      assigned_end_date: '2026-09-05', service_dates: ['2026-09-04', '2026-09-05'],
    };
    mocks.preview.mockResolvedValue(candidate);
    mocks.apply.mockImplementation(async () => {
      facts = { ...facts, current_actual_start_date: '2026-09-04', order_version: 3, scheduling_version: 4 };
      return receipt();
    });
    fireEvent.click(screen.getByRole('button', { name: '預覽日期與逐段排班' }));
    fireEvent.click(await screen.findByRole('button', { name: '確認調整開始日與排班' }));
    await screen.findByText('實際開始日已完成正式回讀：2026-09-04');
    expect(mocks.preview).toHaveBeenCalledTimes(1);
    expect(mocks.preview).toHaveBeenCalledWith(CASE, { new_actual_start_date: '2026-09-04' });
    expect(mocks.apply).toHaveBeenCalledTimes(1);
    expect(mocks.apply).toHaveBeenCalledWith(CASE, {
      operation: 'reschedule', new_actual_start_date: '2026-09-04', expected_order_version: 2,
      expected_scheduling_version: 3, preview_fingerprint: fingerprint, reason: '客戶確認日期',
    }, { idempotencyKey: expect.any(String) });
  });

  it('更改日期後移除舊候選與確認入口，不能套用舊預覽', async () => {
    render(<OrderActualStartPanel caseNo={CASE} />); await open(); await save(false);
    await screen.findByRole('button', { name: '確認調整開始日與排班' });
    fireEvent.change(screen.getByLabelText('更正實際開始日期'), { target: { value: '2026-09-04' } });
    expect(screen.queryByRole('button', { name: '確認調整開始日與排班' })).not.toBeInTheDocument();
    expect(mocks.apply).not.toHaveBeenCalled();
  });
});
