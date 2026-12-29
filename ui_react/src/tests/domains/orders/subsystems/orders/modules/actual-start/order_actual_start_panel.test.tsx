import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { OrderActualStartPanel } from '../../../../../../../components/OrderActualStartPanel';
import { ordersQueryClient } from '../../../../../../../api/orders/order_query_client';
import { orderActualStartClient } from '../../../../../../../api/orders/order_actual_start_client';
import { ordersMutationClient } from '../../../../../../../api/orders/order_mutation_client';
import { OrderMutationValidationError } from '../../../../../../../api/orders/order_mutation_errors';
import { ApiDecodeError, ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';
import { UnsavedChangesProvider, useUnsavedNavigation } from '../../../../../../../components/UnsavedChanges';

afterEach(() => vi.restoreAllMocks());

it('saves an actual start date before formal assignment without downstream roots', async () => {
  vi.spyOn(ordersQueryClient, 'getActualStart')
    .mockResolvedValueOnce({
    case_no: 'MOCK-1', current_actual_start_date: null, planned_start_date: '2026-09-14',
    service_data_locked: false, order_version: 1, scheduling_version: null,
    scheduling_generation: null, client_finance_version: null, payroll_version: null,
    has_formal_assignments: false,
  })
    .mockResolvedValueOnce({
      case_no: 'MOCK-1', current_actual_start_date: '2026-09-15', planned_start_date: '2026-09-14',
      service_data_locked: false, order_version: 2, scheduling_version: null,
      scheduling_generation: null, client_finance_version: null, payroll_version: null,
      has_formal_assignments: false,
    });
  vi.spyOn(orderActualStartClient, 'preview').mockResolvedValue({
    operation: 'date_only', case_no: 'MOCK-1', before_actual_start_date: null,
    after_actual_start_date: '2026-09-15', order_version: 1, scheduling_version: null,
    scheduling_generation: null, client_finance_version: null, payroll_version: null,
    preview_fingerprint: 'a'.repeat(64),
  });
  const apply = vi.spyOn(orderActualStartClient, 'apply').mockResolvedValue({
    operation: 'date_only', case_no: 'MOCK-1', actual_start_date: '2026-09-15',
    order_version: 2, scheduling_version: null, scheduling_generation: null,
    client_finance_version: null, payroll_version: null,
    preview_fingerprint: 'a'.repeat(64), changed: true,
  });
  const onOpenServiceDates = vi.fn();
  render(<OrderActualStartPanel caseNo="MOCK-1" onOpenServiceDates={onOpenServiceDates} />);
  expect(screen.getByRole('button', { name: '讀取實際開始日' })).toHaveClass('order-secondary-action');
  fireEvent.click(screen.getByRole('button', { name: '讀取實際開始日' }));
  fireEvent.change(await screen.findByLabelText('更正實際開始日期'), { target: { value: '2026-09-15' } });
  expect(await screen.findByRole('button', { name: '儲存實際開始日' })).toHaveClass('btn-primary-action');
  fireEvent.click(await screen.findByRole('button', { name: '儲存實際開始日' }));
  expect(await screen.findByText('實際開始日已完成正式回讀：2026-09-15')).toBeInTheDocument();
  expect(apply).toHaveBeenCalledWith('MOCK-1', {
    operation: 'date_only', new_actual_start_date: '2026-09-15',
    expected_order_version: 1, preview_fingerprint: 'a'.repeat(64),
  }, { idempotencyKey: expect.any(String) });
  expect(onOpenServiceDates).not.toHaveBeenCalled();
});

it('recovers a date-only unknown outcome by owner readback without a permanent receipt', async () => {
  vi.spyOn(ordersQueryClient, 'getActualStart')
    .mockResolvedValueOnce({
      case_no: 'MOCK-2', current_actual_start_date: null, planned_start_date: '2026-09-14',
      service_data_locked: false, order_version: 1, scheduling_version: null,
      scheduling_generation: null, client_finance_version: null, payroll_version: null,
      has_formal_assignments: false,
    })
    .mockResolvedValueOnce({
      case_no: 'MOCK-2', current_actual_start_date: '2026-09-15', planned_start_date: '2026-09-14',
      service_data_locked: false, order_version: 2, scheduling_version: null,
      scheduling_generation: null, client_finance_version: null, payroll_version: null,
      has_formal_assignments: false,
    });
  vi.spyOn(orderActualStartClient, 'preview').mockResolvedValue({
    operation: 'date_only', case_no: 'MOCK-2', before_actual_start_date: null,
    after_actual_start_date: '2026-09-15', order_version: 1, scheduling_version: null,
    scheduling_generation: null, client_finance_version: null, payroll_version: null,
    preview_fingerprint: 'b'.repeat(64),
  });
  const apply = vi.spyOn(orderActualStartClient, 'apply').mockRejectedValue(new Error('network lost after save'));
  render(<OrderActualStartPanel caseNo="MOCK-2" />);
  fireEvent.click(screen.getByRole('button', { name: '讀取實際開始日' }));
  fireEvent.change(await screen.findByLabelText('更正實際開始日期'), { target: { value: '2026-09-15' } });
  fireEvent.click(screen.getByRole('button', { name: '儲存實際開始日' }));
  fireEvent.click(await screen.findByRole('button', { name: '以原操作重新確認實際開始日' }));

  expect(await screen.findByText('實際開始日已完成正式回讀：2026-09-15')).toBeInTheDocument();
  expect(apply).toHaveBeenCalledTimes(1);
});

function setupDateOnly(caseNo: string) {
  const facts = {
    case_no: caseNo, current_actual_start_date: null, planned_start_date: '2026-09-14',
    service_data_locked: false, order_version: 1, scheduling_version: null,
    scheduling_generation: null, client_finance_version: null, payroll_version: null,
    has_formal_assignments: false,
  };
  const query = vi.spyOn(ordersQueryClient, 'getActualStart').mockResolvedValue(facts);
  vi.spyOn(orderActualStartClient, 'preview').mockResolvedValue({
    ...facts, operation: 'date_only', before_actual_start_date: null,
    after_actual_start_date: '2026-09-15', preview_fingerprint: 'c'.repeat(64),
  });
  return { facts, query, apply: vi.spyOn(orderActualStartClient, 'apply') };
}

async function startSave() {
  fireEvent.click(screen.getByRole('button', { name: '讀取實際開始日' }));
  fireEvent.change(await screen.findByLabelText('更正實際開始日期'), { target: { value: '2026-09-15' } });
  fireEvent.click(screen.getByRole('button', { name: '儲存實際開始日' }));
}

it.each([{ nominalHours: undefined }, { nominalHours: [4, 8] }])('requires explicit date-only reset confirmation and waits for canonical dates before reporting success (%j)', async ({ nominalHours }) => {
  const caseNo = 'DATE-ONLY-RESET';
  const { facts, query, apply } = setupDateOnly(caseNo);
  const dates = ['2026-09-15', '2026-09-16'];
  const reset = { service_dates: dates, contracted_daily_hours: 4, ...(nominalHours ? { nominal_daily_hours: nominalHours } : {}) };
  vi.mocked(orderActualStartClient.preview).mockResolvedValue({
    operation: 'date_only', case_no: caseNo, before_actual_start_date: null,
    after_actual_start_date: '2026-09-15', order_version: 1, scheduling_version: null,
    scheduling_generation: null, client_finance_version: null, payroll_version: null,
    preview_fingerprint: 'c'.repeat(64), service_date_adjustment_reset: { ...reset, confirmed_version: 6 },
  });
  apply.mockResolvedValue({
    operation: 'date_only', case_no: caseNo, actual_start_date: dates[0],
    order_version: 2, scheduling_version: null, scheduling_generation: null,
    client_finance_version: null, payroll_version: null, preview_fingerprint: 'c'.repeat(64), changed: true,
    service_date_adjustment_reset: { ...reset, confirmed_version: 11 },
  });
  query.mockResolvedValueOnce(facts).mockResolvedValue({ ...facts, current_actual_start_date: dates[0], order_version: 2 });
  const normalDays = dates.map((service_date, index) => ({ service_date, staff_id: 5, hours_override: null, service_hours: nominalHours?.[index] ?? 4 }));
  const normal = {
    case_no: caseNo, order_version: 2, scheduling_version: 0, current_version: 11, contracted_service_days: 2,
    suggested_dates: dates, selectable_dates: dates, current_dates: dates, arrangement_pending: false, bound_staff: [],
    date_adjustment: { contracted_daily_hours: 4, total_hours: nominalHours ? 12 : 8, days: normalDays, pairs: [], staff: [], first_schedule_days: [], ...(nominalHours ? { nominal_daily_hours: nominalHours } : {}) },
  };
  vi.spyOn(ordersMutationClient, 'getServiceDates')
    .mockResolvedValueOnce({ ...normal, current_version: 10 })
    .mockResolvedValue(normal);
  const onObserved = vi.fn();
  render(<OrderActualStartPanel caseNo={caseNo} onObserved={onObserved} />);
  await startSave();
  const confirmReset = await screen.findByRole('button', { name: '取消合併／分裂結果並重新排班' });
  expect(screen.getByText(nominalHours ? '重排後為 2 天，共 12 小時。' : '重排後為 2 天，每天 4 小時。')).toBeInTheDocument();
  if (nominalHours) expect(screen.getByRole('button', { name: '服務日期 ' + dates[1] })).toHaveTextContent('8h');
  expect(apply).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: '儲存實際開始日' })).not.toBeInTheDocument();
  fireEvent.click(confirmReset);
  const readAgain = await screen.findByRole('button', { name: '讀取重排結果' });
  expect(onObserved).not.toHaveBeenCalled();
  fireEvent.click(readAgain);
  expect(await screen.findByText('實際開始日已完成正式回讀：2026-09-15')).toBeInTheDocument();
  expect(onObserved).toHaveBeenCalledExactlyOnceWith('date_only');
  expect(apply).toHaveBeenCalledExactlyOnceWith(caseNo, expect.objectContaining({
    operation: 'date_only', reset_service_date_adjustments: true,
  }), { idempotencyKey: expect.any(String) });
});

it('explains an unreadable preview without showing the raw decoder message', async () => {
  const { apply } = setupDateOnly('PREVIEW-DECODE');
  vi.mocked(orderActualStartClient.preview).mockRejectedValue(new ApiDecodeError('Unrecognized key: internal_field'));
  render(<OrderActualStartPanel caseNo="PREVIEW-DECODE" />);
  await startSave();
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('無法讀取實際開始日的預覽，本次未儲存');
  expect(alert).not.toHaveTextContent('internal_field');
  expect(apply).not.toHaveBeenCalled();
});

it('unlocks after a definite database constraint rejection', async () => {
  const { apply } = setupDateOnly('CONSTRAINT-REJECT');
  apply.mockRejectedValue(new OrderMutationValidationError({ code: 'actual_start_persistence_constraint_violation', message: '本次未套用' }));
  const onBusyChange = vi.fn();
  render(<OrderActualStartPanel caseNo="CONSTRAINT-REJECT" onBusyChange={onBusyChange} />);
  await startSave();
  expect(await screen.findByRole('alert')).toHaveTextContent('本次未套用');
  expect(screen.getByRole('button', { name: '讀取實際開始日' })).toBeEnabled();
  expect(orderMutationFlowStore.getActualStart('CONSTRAINT-REJECT')).toBeUndefined();
  expect(onBusyChange).toHaveBeenLastCalledWith(false);
});

it('releases an old unknown operation when same-key recovery confirms a constraint rejection', async () => {
  const { apply } = setupDateOnly('CONSTRAINT-RECOVER');
  apply.mockRejectedValueOnce(new Error('connection lost'))
    .mockRejectedValueOnce(new OrderMutationValidationError({ code: 'actual_start_persistence_constraint_violation', message: '本次未套用' }));
  render(<OrderActualStartPanel caseNo="CONSTRAINT-RECOVER" />);
  await startSave();
  fireEvent.click(await screen.findByRole('button', { name: '以原操作重新確認實際開始日' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('本次未套用'));
  expect(apply.mock.calls[1]).toEqual(apply.mock.calls[0]);
  expect(screen.getByRole('button', { name: '讀取實際開始日' })).toBeEnabled();
  expect(orderMutationFlowStore.getActualStart('CONSTRAINT-RECOVER')).toBeUndefined();
});

it('keeps the original command blocked when recovery is denied before its result is known', async () => {
  const { apply } = setupDateOnly('UNKNOWN-FORBIDDEN');
  apply.mockRejectedValueOnce(new Error('connection lost'))
    .mockRejectedValueOnce(new ApiHttpError(403, 'forbidden', '權限不足'));
  render(<OrderActualStartPanel caseNo="UNKNOWN-FORBIDDEN" />);
  await startSave();
  fireEvent.click(await screen.findByRole('button', { name: '以原操作重新確認實際開始日' }));
  await waitFor(() => expect(apply).toHaveBeenCalledTimes(2));
  expect(await screen.findByRole('alert')).toHaveTextContent('結果仍未確認');
  expect(orderMutationFlowStore.getActualStart('UNKNOWN-FORBIDDEN')?.status).toBe('outcome_unknown');
  expect(screen.getByRole('button', { name: '讀取實際開始日' })).toBeDisabled();
});

it('does not invent an empty reason change and supports saving from the leave dialog', async () => {
  const { facts, query, apply } = setupDateOnly('SAVE-LEAVE');
  query.mockResolvedValueOnce(facts).mockResolvedValue({ ...facts, current_actual_start_date: '2026-09-15', order_version: 2 });
  apply.mockResolvedValue({
    operation: 'date_only', case_no: 'SAVE-LEAVE', actual_start_date: '2026-09-15',
    order_version: 2, scheduling_version: null, scheduling_generation: null,
    client_finance_version: null, payroll_version: null,
    preview_fingerprint: 'c'.repeat(64), changed: true,
  });
  const leave = vi.fn();
  function Page() {
    const { requestLeave } = useUnsavedNavigation();
    return <><OrderActualStartPanel caseNo="SAVE-LEAVE" /><button onClick={() => requestLeave(leave)}>離開案件</button></>;
  }
  render(<UnsavedChangesProvider><Page /></UnsavedChangesProvider>);
  fireEvent.click(screen.getByRole('button', { name: '讀取實際開始日' }));
  const input = await screen.findByLabelText('更正實際開始日期');
  fireEvent.click(screen.getByRole('button', { name: '離開案件' }));
  expect(leave).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  fireEvent.change(input, { target: { value: '2026-09-15' } });
  fireEvent.change(screen.getByLabelText('原因（選填）'), { target: { value: '客戶確認日期' } });
  fireEvent.click(screen.getByRole('button', { name: '離開案件' }));
  fireEvent.click(await screen.findByRole('button', { name: '儲存變更並離開' }));
  await waitFor(() => expect(leave).toHaveBeenCalledTimes(2));
  expect(apply).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
});

it('allows leaving an unknown outcome and reopening it with the original command', async () => {
  const { apply } = setupDateOnly('DEFER-UNKNOWN');
  let rejectApply!: (error: Error) => void;
  apply.mockImplementationOnce(() => new Promise((_, reject) => { rejectApply = reject; }))
    .mockRejectedValue(new Error('still unavailable'));
  function Page() {
    const [open, setOpen] = useState(true);
    const { requestLeave } = useUnsavedNavigation();
    return open
      ? <OrderActualStartPanel caseNo="DEFER-UNKNOWN" onLeavePending={() => requestLeave(() => setOpen(false))} />
      : <button onClick={() => setOpen(true)}>重新開啟案件</button>;
  }
  render(<UnsavedChangesProvider><Page /></UnsavedChangesProvider>);
  await startSave();
  await waitFor(() => expect(apply).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole('button', { name: '保留原操作並返回待辦看板' })).not.toBeInTheDocument();
  await act(async () => rejectApply(new Error('connection lost')));
  const original = orderMutationFlowStore.getActualStart('DEFER-UNKNOWN')?.command;
  fireEvent.click(await screen.findByRole('button', { name: '保留原操作並返回待辦看板' }));
  const discard = await screen.findByRole('button', { name: '捨棄變更並離開' });
  expect(discard).toBeEnabled();
  fireEvent.click(discard);
  expect(orderMutationFlowStore.getActualStart('DEFER-UNKNOWN')?.command).toBe(original);
  fireEvent.click(await screen.findByRole('button', { name: '重新開啟案件' }));
  fireEvent.click(await screen.findByRole('button', { name: '以原操作重新確認實際開始日' }));
  await waitFor(() => expect(apply).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('結果仍未確認'));
  expect(apply.mock.calls[1]).toEqual(apply.mock.calls[0]);
});

it('shows draft conflict calendar with disabled apply, resolves conflict by assigning substitute staff, and submits overrides', async () => {
  const queryFacts = {
    case_no: '115000118',
    current_actual_start_date: null,
    planned_start_date: '2027-01-18',
    service_data_locked: false,
    order_version: 1,
    scheduling_version: 2,
    scheduling_generation: 1,
    client_finance_version: 3,
    payroll_version: 4,
    has_formal_assignments: true,
  };
  const updatedFacts = {
    ...queryFacts,
    current_actual_start_date: '2027-01-25',
    order_version: 2,
    scheduling_version: 3,
    scheduling_generation: 2,
  };
  vi.spyOn(ordersQueryClient, 'getActualStart')
    .mockResolvedValueOnce(queryFacts)
    .mockResolvedValueOnce(updatedFacts);

  const conflictedPreview = {
    operation: 'reschedule' as const,
    before_actual_start_date: null,
    after_actual_start_date: '2027-01-25',
    actual_end_date: '2027-01-28',
    order_version: 1,
    scheduling_version: 2,
    scheduling_generation: 1,
    can_apply: false,
    preview_fingerprint: null,
    conflicts: [
      {
        date: '2027-01-27',
        staff_id: 10,
        staff_name: '林敏真',
        conflict_type: 'case_schedule' as const,
        conflict_case_no: '115000204',
        message: '與案件 115000204 排班衝突',
      },
      {
        date: '2027-01-28',
        staff_id: 10,
        staff_name: '林敏真',
        conflict_type: 'case_schedule' as const,
        conflict_case_no: '115000204',
        message: '與案件 115000204 排班衝突',
      },
    ],
    actual_start: {
      case_no: '115000118',
      kind: 'first_confirmation' as const,
      expected_order_version: 1,
      expected_scheduling_version: 2,
      source_generation_number: 1,
      original_actual_start_date: null,
      original_scheduling_root_date: '2027-01-18',
      new_actual_start_date: '2027-01-25',
      shift_days: 7,
      assignments: [
        {
          source_assignment_id: 11,
          staff_id: 10,
          sequence: 1,
          assigned_start_date: '2027-01-25',
          assigned_end_date: '2027-01-28',
          service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-28'],
          actual_hours: 32,
        },
      ],
      official_service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-28'],
      actual_end_date: '2027-01-28',
      fingerprint: 'a'.repeat(64),
    },
    scheduling: {
      case_no: '115000118',
      generation_number: 2,
      expected_aggregate_version: 2,
      resulting_aggregate_version: 3,
      cancelled_assignment_ids: [11],
      assignments: [
        {
          candidate_key: '115000118:g2:a1',
          source_assignment_id: 11,
          staff_id: 10,
          sequence: 1,
          assigned_start_date: '2027-01-25',
          assigned_end_date: '2027-01-28',
          service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-28'],
          actual_hours: 32,
          lineage_source_assignment_ids: [11],
          double_pay_dates: [],
        },
      ],
      buffers: [],
    },
    lifecycle_impact: {
      case_no: '115000118',
      before_status: '訂單成立' as const,
      after_status: '訂單成立' as const,
      actual_end_date: '2027-01-28',
      completion_instant: '2027-01-28T17:00:00+08:00',
      business_date: '2027-01-10',
      service_completion_reached: false,
      service_data_lock_was_present: false,
      service_data_lock_should_exist: false,
      alert_codes: [],
      fingerprint: 'b'.repeat(64),
    },
  };

  const resolvedPreview = {
    ...conflictedPreview,
    can_apply: true,
    conflicts: [],
    preview_fingerprint: 'c'.repeat(64),
    actual_start: {
      ...conflictedPreview.actual_start,
      assignments: [
        {
          source_assignment_id: 11,
          staff_id: 10,
          sequence: 1,
          assigned_start_date: '2027-01-25',
          assigned_end_date: '2027-01-26',
          service_dates: ['2027-01-25', '2027-01-26'],
          actual_hours: 16,
        },
        {
          source_assignment_id: null,
          staff_id: 20,
          sequence: 2,
          assigned_start_date: '2027-01-27',
          assigned_end_date: '2027-01-28',
          service_dates: ['2027-01-27', '2027-01-28'],
          actual_hours: 16,
        },
      ],
    },
    scheduling: {
      ...conflictedPreview.scheduling,
      assignments: [
        {
          candidate_key: '115000118:g2:a1',
          source_assignment_id: 11,
          staff_id: 10,
          sequence: 1,
          assigned_start_date: '2027-01-25',
          assigned_end_date: '2027-01-26',
          service_dates: ['2027-01-25', '2027-01-26'],
          actual_hours: 16,
          lineage_source_assignment_ids: [11],
          double_pay_dates: [],
        },
        {
          candidate_key: '115000118:g2:a2',
          source_assignment_id: null,
          staff_id: 20,
          sequence: 2,
          assigned_start_date: '2027-01-27',
          assigned_end_date: '2027-01-28',
          service_dates: ['2027-01-27', '2027-01-28'],
          actual_hours: 16,
          lineage_source_assignment_ids: [11],
          double_pay_dates: [],
        },
      ],
    },
  };

  const previewSpy = vi.spyOn(orderActualStartClient, 'preview')
    .mockResolvedValueOnce(conflictedPreview)
    .mockResolvedValueOnce(resolvedPreview);
  const applySpy = vi.spyOn(orderActualStartClient, 'apply').mockResolvedValue({
    operation: 'reschedule',
    case_no: '115000118',
    order_version: 2,
    scheduling_version: 3,
    scheduling_generation: 2,
    lifecycle_status: '訂單成立',
    service_data_lock_formed: false,
    cancelled_assignment_ids: [11],
    created_assignment_keys: ['115000118:g2:a1', '115000118:g2:a2'],
    official_service_day_count: 4,
    official_service_hours: 32,
    preview_fingerprint: 'c'.repeat(64),
  });

  render(
    <OrderActualStartPanel
      caseNo="115000118"
      staffNames={{ 10: '林敏真', 20: '王代班' }}
    />,
  );
  fireEvent.click(screen.getByRole('button', { name: '讀取實際開始日' }));
  fireEvent.change(await screen.findByLabelText('更正實際開始日期'), {
    target: { value: '2027-01-25' },
  });
  fireEvent.click(screen.getByRole('button', { name: '預覽日期與逐段排班' }));

  expect(await screen.findByText(/草稿排班有 2 筆檔期衝突/)).toBeInTheDocument();
  expect(screen.getAllByText(/與案件 115000204 排班衝突/)).toHaveLength(2);
  const applyButton = screen.getByRole('button', { name: '確認調整開始日與排班' });
  expect(applyButton).toBeDisabled();

  fireEvent.change(screen.getByLabelText('選擇衝突日代班月嫂'), {
    target: { value: '20' },
  });
  fireEvent.click(screen.getByRole('button', { name: '指派代班並重新預覽' }));

  await waitFor(() => expect(previewSpy).toHaveBeenNthCalledWith(2, '115000118', {
    new_actual_start_date: '2027-01-25',
    date_staff_overrides: { '2027-01-27': 20, '2027-01-28': 20 },
  }));
  expect(await screen.findByRole('heading', { name: '王代班' })).toBeInTheDocument();
  expect(screen.queryByText(/草稿排班有.*筆檔期衝突/)).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: '確認調整開始日與排班' })).toBeEnabled();

  fireEvent.click(screen.getByRole('button', { name: '確認調整開始日與排班' }));
  expect(await screen.findByText('實際開始日已完成正式回讀：2027-01-25')).toBeInTheDocument();
  expect(applySpy).toHaveBeenCalledWith(
    '115000118',
    expect.objectContaining({
      operation: 'reschedule',
      new_actual_start_date: '2027-01-25',
      date_staff_overrides: { '2027-01-27': 20, '2027-01-28': 20 },
      preview_fingerprint: 'c'.repeat(64),
    }),
    { idempotencyKey: expect.any(String) },
  );
});

it('reconciles substitute date_staff_overrides when calendar dates are edited after substitute assignment', async () => {
  const queryFacts = {
    case_no: '115000118',
    current_actual_start_date: null,
    planned_start_date: '2027-01-18',
    service_data_locked: false,
    order_version: 1,
    scheduling_version: 2,
    scheduling_generation: 1,
    client_finance_version: 3,
    payroll_version: 4,
    has_formal_assignments: true,
  };
  vi.spyOn(ordersQueryClient, 'getActualStart')
    .mockResolvedValueOnce(queryFacts)
    .mockResolvedValueOnce({
      ...queryFacts,
      current_actual_start_date: '2027-01-25',
      order_version: 2,
      scheduling_version: 3,
      scheduling_generation: 2,
    });

  const baseLifecycle = {
    case_no: '115000118',
    before_status: '訂單成立' as const,
    after_status: '訂單成立' as const,
    actual_end_date: '2027-01-28',
    completion_instant: '2027-01-28T17:00:00+08:00',
    business_date: '2027-01-10',
    service_completion_reached: false,
    service_data_lock_was_present: false,
    service_data_lock_should_exist: false,
    alert_codes: [],
    fingerprint: 'b'.repeat(64),
  };

  const conflictedPreview = {
    operation: 'reschedule' as const,
    before_actual_start_date: null,
    after_actual_start_date: '2027-01-25',
    actual_end_date: '2027-01-28',
    order_version: 1,
    scheduling_version: 2,
    scheduling_generation: 1,
    can_apply: false,
    preview_fingerprint: null,
    conflicts: [
      {
        date: '2027-01-27',
        staff_id: 10,
        staff_name: '林敏真',
        conflict_type: 'case_schedule' as const,
        conflict_case_no: '115000204',
        message: '與案件 115000204 排班衝突',
      },
      {
        date: '2027-01-28',
        staff_id: 10,
        staff_name: '林敏真',
        conflict_type: 'case_schedule' as const,
        conflict_case_no: '115000204',
        message: '與案件 115000204 排班衝突',
      },
    ],
    actual_start: {
      case_no: '115000118',
      kind: 'first_confirmation' as const,
      expected_order_version: 1,
      expected_scheduling_version: 2,
      source_generation_number: 1,
      original_actual_start_date: null,
      original_scheduling_root_date: '2027-01-18',
      new_actual_start_date: '2027-01-25',
      shift_days: 7,
      assignments: [
        {
          source_assignment_id: 11,
          staff_id: 10,
          sequence: 1,
          assigned_start_date: '2027-01-25',
          assigned_end_date: '2027-01-28',
          service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-28'],
          actual_hours: 32,
        },
      ],
      official_service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-28'],
      actual_end_date: '2027-01-28',
      fingerprint: 'a'.repeat(64),
    },
    scheduling: {
      case_no: '115000118',
      generation_number: 2,
      expected_aggregate_version: 2,
      resulting_aggregate_version: 3,
      cancelled_assignment_ids: [11],
      assignments: [
        {
          candidate_key: '115000118:g2:a1',
          source_assignment_id: 11,
          staff_id: 10,
          sequence: 1,
          assigned_start_date: '2027-01-25',
          assigned_end_date: '2027-01-28',
          service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-28'],
          actual_hours: 32,
          lineage_source_assignment_ids: [11],
          double_pay_dates: [],
        },
      ],
      buffers: [],
    },
    lifecycle_impact: baseLifecycle,
  };

  const splitPreview = {
    ...conflictedPreview,
    can_apply: true,
    conflicts: [],
    preview_fingerprint: 'c'.repeat(64),
    actual_start: {
      ...conflictedPreview.actual_start,
      assignments: [
        {
          source_assignment_id: 11,
          staff_id: 10,
          sequence: 1,
          assigned_start_date: '2027-01-25',
          assigned_end_date: '2027-01-26',
          service_dates: ['2027-01-25', '2027-01-26'],
          actual_hours: 16,
        },
        {
          source_assignment_id: null,
          staff_id: 20,
          sequence: 2,
          assigned_start_date: '2027-01-27',
          assigned_end_date: '2027-01-28',
          service_dates: ['2027-01-27', '2027-01-28'],
          actual_hours: 16,
        },
      ],
    },
    scheduling: {
      ...conflictedPreview.scheduling,
      assignments: [
        {
          candidate_key: '115000118:g2:a1',
          source_assignment_id: 11,
          staff_id: 10,
          sequence: 1,
          assigned_start_date: '2027-01-25',
          assigned_end_date: '2027-01-26',
          service_dates: ['2027-01-25', '2027-01-26'],
          actual_hours: 16,
          lineage_source_assignment_ids: [11],
          double_pay_dates: [],
        },
        {
          candidate_key: '115000118:g2:a2',
          source_assignment_id: null,
          staff_id: 20,
          sequence: 2,
          assigned_start_date: '2027-01-27',
          assigned_end_date: '2027-01-28',
          service_dates: ['2027-01-27', '2027-01-28'],
          actual_hours: 16,
          lineage_source_assignment_ids: [11],
          double_pay_dates: [],
        },
      ],
    },
  };

  const shiftedSplitPreview = {
    ...splitPreview,
    actual_end_date: '2027-01-29',
    preview_fingerprint: 'd'.repeat(64),
    actual_start: {
      ...splitPreview.actual_start,
      official_service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-29'],
      actual_end_date: '2027-01-29',
      assignments: [
        splitPreview.actual_start.assignments[0],
        {
          source_assignment_id: null,
          staff_id: 20,
          sequence: 2,
          assigned_start_date: '2027-01-27',
          assigned_end_date: '2027-01-29',
          service_dates: ['2027-01-27', '2027-01-29'],
          actual_hours: 16,
        },
      ],
    },
    scheduling: {
      ...splitPreview.scheduling,
      assignments: [
        splitPreview.scheduling.assignments[0],
        {
          candidate_key: '115000118:g2:a2',
          source_assignment_id: null,
          staff_id: 20,
          sequence: 2,
          assigned_start_date: '2027-01-27',
          assigned_end_date: '2027-01-29',
          service_dates: ['2027-01-27', '2027-01-29'],
          actual_hours: 16,
          lineage_source_assignment_ids: [11],
          double_pay_dates: [],
        },
      ],
    },
    lifecycle_impact: { ...baseLifecycle, actual_end_date: '2027-01-29' },
  };

  const previewSpy = vi.spyOn(orderActualStartClient, 'preview')
    .mockResolvedValueOnce(conflictedPreview)
    .mockResolvedValueOnce(splitPreview)
    .mockResolvedValueOnce(shiftedSplitPreview);
  const applySpy = vi.spyOn(orderActualStartClient, 'apply').mockResolvedValue({
    operation: 'reschedule',
    case_no: '115000118',
    order_version: 2,
    scheduling_version: 3,
    scheduling_generation: 2,
    lifecycle_status: '訂單成立',
    service_data_lock_formed: false,
    cancelled_assignment_ids: [11],
    created_assignment_keys: ['115000118:g2:a1', '115000118:g2:a2'],
    official_service_day_count: 4,
    official_service_hours: 32,
    preview_fingerprint: 'd'.repeat(64),
  });

  render(
    <OrderActualStartPanel
      caseNo="115000118"
      staffNames={{ 10: '林敏真', 20: '王代班' }}
    />,
  );
  fireEvent.click(screen.getByRole('button', { name: '讀取實際開始日' }));
  fireEvent.change(await screen.findByLabelText('更正實際開始日期'), {
    target: { value: '2027-01-25' },
  });
  fireEvent.click(screen.getByRole('button', { name: '預覽日期與逐段排班' }));
  expect(await screen.findByText(/草稿排班有 2 筆檔期衝突/)).toBeInTheDocument();

  fireEvent.change(screen.getByLabelText('選擇衝突日代班月嫂'), {
    target: { value: '20' },
  });
  fireEvent.click(screen.getByRole('button', { name: '指派代班並重新預覽' }));
  const subHeading = await screen.findByRole('heading', { name: '王代班' });
  const subSection = subHeading.closest('section');
  if (!subSection) throw new Error('expected substitute section');

  fireEvent.click(within(subSection).getByRole('button', { name: /服務日期 2027-01-28/ }));
  fireEvent.click(within(subSection).getByRole('button', { name: /服務日期 2027-01-29/ }));
  fireEvent.click(screen.getByRole('button', { name: '重新預覽調整後的排班' }));

  await waitFor(() => expect(previewSpy).toHaveBeenNthCalledWith(3, '115000118', {
    new_actual_start_date: '2027-01-25',
    selected_service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-29'],
    date_staff_overrides: { '2027-01-27': 20, '2027-01-29': 20 },
  }));

  const applyButton = await screen.findByRole('button', { name: '確認調整開始日與排班' });
  await waitFor(() => expect(applyButton).toBeEnabled());
  fireEvent.click(applyButton);

  expect(await screen.findByText('實際開始日已完成正式回讀：2027-01-25')).toBeInTheDocument();
  expect(applySpy).toHaveBeenCalledWith(
    '115000118',
    expect.objectContaining({
      operation: 'reschedule',
      new_actual_start_date: '2027-01-25',
      selected_service_dates: ['2027-01-25', '2027-01-26', '2027-01-27', '2027-01-29'],
      date_staff_overrides: { '2027-01-27': 20, '2027-01-29': 20 },
      preview_fingerprint: 'd'.repeat(64),
    }),
    { idempotencyKey: expect.any(String) },
  );
});
