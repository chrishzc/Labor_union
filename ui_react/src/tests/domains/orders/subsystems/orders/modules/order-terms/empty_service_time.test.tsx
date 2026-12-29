// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  OrderTermsInputSchema,
  OrderTermsPreviewPayloadSchema,
  OrderTermsPreviewSchema,
  OrderTermsQuerySchema,
  OrderTermsReceiptSchema,
  orderTermsMutationClient,
} from '../../../../../../../api/orders/order_terms_mutation_client';
import { OrderTermsMutationPanel } from '../../../../../../../components/OrderTermsMutationPanel';
import { schedulePrecisionClient, type SchedulePrecisionResult } from '../../../../../../../api/scheduling/schedule_precision_client';

vi.mock('../../../../../../../api/orders/order_terms_mutation_client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../../../../../api/orders/order_terms_mutation_client')>();
  return {
    ...actual,
    orderTermsMutationClient: { query: vi.fn(), preview: vi.fn(), apply: vi.fn() },
  };
});

const emptyTime = { start_time: null, end_time: null, end_day_offset: null };

function queryFixture() {
  return OrderTermsQuerySchema.parse({
    case_no: 'ISSUE-337-TEST',
    order_version: 3,
    scheduling_version: 2,
    scheduling_generation: 1,
    client_finance_version: 4,
    payroll_version: 5,
    service_data_locked: false,
    confirmed_service_dates: [],
    confirmed_service_date_version: null,
    assignments: [],
    terms: {
      planned_start_date: '2026-10-01',
      service_days: 5,
      service_hours_per_day: 8,
      requires_cooking: null,
      floor_fee_ntd: 0,
      service_time: { ...emptyTime },
    },
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(orderTermsMutationClient.preview).mockImplementation(async (_caseNo, payload) => {
    const parsed = OrderTermsPreviewPayloadSchema.parse(payload);
    const current = queryFixture();
    return OrderTermsPreviewSchema.parse({
      before: current.terms,
      after: parsed.proposed_terms,
      order_version: 3,
      scheduling_version: 2,
      scheduling_generation: 1,
      client_finance_version: 4,
      payroll_version: 5,
      scheduling: {},
      client_finance_impact: {},
      payroll_impact: {},
      lifecycle_impact: {},
      requires_formal_apply: false,
      preview_fingerprint: 'a'.repeat(64),
    });
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const previewButton = () => screen.getByRole('button', { name: '儲存服務條件' });

async function submittedTerms() {
  await waitFor(() => expect(orderTermsMutationClient.preview).toHaveBeenCalledTimes(1));
  return vi.mocked(orderTermsMutationClient.preview).mock.calls[0][1].proposed_terms;
}

it('replaces started-service dates directly in the calendar and previews with an empty reason', async () => {
  const originalDates = ['2026-10-01', '2026-10-02', '2026-10-03', '2026-10-05', '2026-10-06'];
  const query = OrderTermsQuerySchema.parse({
    ...queryFixture(),
    actual_start_date: originalDates[0],
    service_quantity_lock_reason: 'service_started',
    confirmed_service_dates: originalDates,
    assignments: [{ assignment_id: 42, staff_id: 7, service_days: 5, service_dates: originalDates }],
  });
  const calculate = vi.spyOn(schedulePrecisionClient, 'calculate');
  render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);
  fireEvent.click(screen.getByRole('button', { name: '解除鎖定並修改' }));
  fireEvent.change(screen.getByLabelText('服務天數'), { target: { value: '6' } });
  expect(screen.queryByLabelText('替代日期排休方式')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /試算.*日期/ })).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: '服務日期 2026-10-01' })).toBeDisabled();
  const preview = screen.getByRole('button', { name: '預覽服務條件與排班' });
  expect(preview).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-07' }));
  expect(screen.getByLabelText('條款變更原因')).toHaveValue('');
  expect(preview).toBeEnabled();
  fireEvent.click(preview);
  await screen.findByRole('button', { name: '確認並儲存' });
  const expected = [...originalDates, '2026-10-07'];
  expect(vi.mocked(orderTermsMutationClient.preview).mock.calls[0][1]).toMatchObject({
    allow_started_service_change: true,
    replacement_service_dates: expected,
    replacement_allocations: [{ assignment_id: 42, service_days: 6, service_dates: expected }],
  });
  expect(calculate).not.toHaveBeenCalled();
});

it.each([14, 200])('keeps every existing service date when replanning 60 workdays with a %i-day additional pause', async (pauseDays) => {
  const actualStart = '2026-10-01';
  const dates: string[] = [];
  for (let offset = 0; dates.length < 60; offset++) {
    const day = new Date(Date.parse(actualStart) + offset * 86_400_000);
    if (day.getUTCDay() === 0 || day.getUTCDay() === 6 || (offset >= 7 && offset < 7 + pauseDays)) continue;
    dates.push(day.toISOString().slice(0, 10));
  }
  expect(Date.parse(dates.at(-1)!) - Date.parse(actualStart)).toBeGreaterThan(89 * 86_400_000);
  const fixture = queryFixture();
  const query = OrderTermsQuerySchema.parse({
    ...fixture,
    terms: { ...fixture.terms, service_days: 60 },
    actual_start_date: actualStart,
    service_quantity_lock_reason: 'service_started',
    confirmed_service_dates: dates,
    assignments: [{ assignment_id: 42, staff_id: 7, service_days: 60, service_dates: dates }],
  });
  render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);
  fireEvent.click(screen.getByRole('button', { name: '解除鎖定並修改' }));
  fireEvent.click(screen.getByRole('button', { name: '重新排班' }));
  expect(screen.getByText('60／60 天')).toBeVisible();
  expect(screen.getByText(dates.at(-1)!)).toBeVisible();
  const preview = screen.getByRole('button', { name: '預覽服務條件與排班' });
  expect(preview).toBeEnabled();
  fireEvent.click(preview);
  await screen.findByRole('button', { name: '確認並儲存' });
  expect(vi.mocked(orderTermsMutationClient.preview).mock.calls[0][1]).toMatchObject({
    allow_started_service_change: true,
    replacement_service_dates: dates,
    replacement_allocations: [{ assignment_id: 42, service_days: 60, service_dates: dates }],
  });
});

it('saves 15 to 12 service days from the registry and reads back the replacement', async () => {
  const fixture = queryFixture();
  const registry = { ...fixture, service_mode: '週休2日' as const, terms: { ...fixture.terms, service_days: 15 } };
  const originalDates = ['2026-10-01','2026-10-02','2026-10-05','2026-10-06','2026-10-07','2026-10-08','2026-10-09','2026-10-12','2026-10-13','2026-10-14','2026-10-15','2026-10-16','2026-10-19','2026-10-20','2026-10-21'];
  const dates = originalDates.slice(0, 12);
  const current = {
    ...registry,
    confirmed_service_dates: originalDates,
    confirmed_service_date_version: 1,
    assignments: [{ assignment_id: 42, staff_id: 7, service_days: 15 }],
  };
  const refreshed = {
    ...current,
    order_version: 4,
    scheduling_version: 3,
    scheduling_generation: 2,
    terms: { ...current.terms, service_days: 12 },
    confirmed_service_dates: dates,
    confirmed_service_date_version: 2,
    assignments: [{ assignment_id: 43, staff_id: 7, service_days: 12 }],
  };
  vi.mocked(orderTermsMutationClient.query).mockResolvedValueOnce(current).mockResolvedValueOnce(refreshed);
  const ordinaryPreview = vi.mocked(orderTermsMutationClient.preview).getMockImplementation()!;
  vi.mocked(orderTermsMutationClient.preview).mockImplementation(async (...args) => ({
    ...await ordinaryPreview(...args),
    before: current.terms,
    requires_formal_apply: true,
  }));
  vi.mocked(orderTermsMutationClient.apply).mockResolvedValue(OrderTermsReceiptSchema.parse({
    case_no: current.case_no, order_version: 4, scheduling_version: 3, scheduling_generation: 2,
    client_finance_version: 4, payroll_version: 5, lifecycle_status: '洽談中',
    service_data_lock_formed: false, cancelled_assignment_ids: [42], created_assignment_keys: ['replacement'],
    official_service_day_count: 12, official_service_hours: 96, preview_fingerprint: 'a'.repeat(64),
  }));
  const calculate = vi.spyOn(schedulePrecisionClient, 'calculate').mockResolvedValue({
    actual_start_date: dates[0], actual_end_date: dates[11], target_service_days: 12, total_calendar_days: 16,
    actual_work_days_count: 12, rest_days_count: 4, national_holidays_found: [], total_estimated_salary: null,
    weekly_stats: [],
    day_by_day: dates.map((date, index) => ({ date, day_num: index + 1, is_work_day: true, is_rest_day: false, holiday_name: null })),
  });

  render(<OrderTermsMutationPanel caseNo={registry.case_no} query={registry} fromRegistry />);
  expect(screen.queryByLabelText('服務天數')).not.toBeInTheDocument();
  const days = await screen.findByLabelText('服務天數');
  expect(days).toHaveValue(15);
  fireEvent.change(days, { target: { value: '12' } });

  expect(screen.getByRole('group', { name: '重新排班' })).toBeInTheDocument();
  expect(previewButton()).toBeDisabled();
  expect(screen.queryByLabelText('指派 42 新服務天數')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '試算替代日期（選用）' })).not.toBeInTheDocument();
  await screen.findByText('沿用「週休2日」：2026-10-01 ～ 2026-10-16，共 12 天');
  expect(calculate).toHaveBeenCalledExactlyOnceWith({ case_no: registry.case_no, actual_start_date: dates[0],
    target_service_days: 12, service_mode: '週休2日' }, { signal: expect.any(AbortSignal) });
  expect(previewButton()).toBeEnabled();
  fireEvent.click(previewButton());

  await screen.findByText('服務條件已儲存並重新讀取確認；合約服務 12 日。');
  const replacement = {
    proposed_terms: refreshed.terms,
    replacement_service_dates: dates,
    replacement_allocations: [{ assignment_id: 42, service_days: 12 }],
  };
  expect(orderTermsMutationClient.preview).toHaveBeenCalledWith(registry.case_no, replacement, expect.anything());
  expect(orderTermsMutationClient.apply).toHaveBeenCalledExactlyOnceWith(registry.case_no, expect.objectContaining({
    ...replacement, expected_order_version: 3, expected_scheduling_version: 2, requires_formal_apply: true,
  }), { idempotencyKey: expect.any(String) });
  expect(orderTermsMutationClient.query).toHaveBeenCalledTimes(2);
});


it('shows an actionable missing mode and no-op reason, and only enables changed dates after automatic calculation', async () => {
  const initial = { ...queryFixture(), service_mode: null };
  const dates = ['2026-10-01', '2026-10-02'];
  const calculate = vi.spyOn(schedulePrecisionClient, 'calculate').mockResolvedValue(precisionResult(dates));
  render(<OrderTermsMutationPanel caseNo={initial.case_no} query={initial} />);
  expect(screen.getByText('尚未修改任何條件。')).toBeInTheDocument();
  expect(previewButton()).toBeDisabled();
  fireEvent.change(screen.getByLabelText('服務天數'), { target: { value: '2' } });
  expect(previewButton()).toBeDisabled();
  expect(previewButton()).toHaveAccessibleDescription('本案尚未設定排休方式，請先選擇。');
  expect(calculate).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '週休2日' }));
  await screen.findByText('依「週休2日」：2026-10-01 ～ 2026-10-02，共 2 天');
  expect(previewButton()).toBeEnabled();
  expect(calculate).toHaveBeenCalledWith({
    case_no: initial.case_no, actual_start_date: dates[0], target_service_days: 2, service_mode: '週休2日',
  }, { signal: expect.any(AbortSignal) });
});

function precisionResult(dates: string[]): SchedulePrecisionResult {
  return { actual_start_date: dates[0], actual_end_date: dates.at(-1)!, target_service_days: dates.length,
    total_calendar_days: dates.length, actual_work_days_count: dates.length, rest_days_count: 0,
    national_holidays_found: [], total_estimated_salary: null, weekly_stats: [],
    day_by_day: dates.map((date, index) => ({ date, day_num: index + 1, is_work_day: true, is_rest_day: false, holiday_name: null })),
  };
}

it('aborts superseded automatic calculations, ignores late results, and defaults to the next case mode', async () => {
  const old = { ...queryFixture(), service_mode: '休周日' as const, confirmed_service_dates: ['2026-10-01'], confirmed_service_date_version: 1 };
  let resolveOld!: (data: SchedulePrecisionResult) => void;
  let resolveNew!: (data: SchedulePrecisionResult) => void;
  let resolveNext!: (data: SchedulePrecisionResult) => void;
  const calculate = vi.spyOn(schedulePrecisionClient, 'calculate')
    .mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve; }))
    .mockImplementationOnce(() => new Promise(resolve => { resolveNew = resolve; }))
    .mockImplementationOnce(() => new Promise(resolve => { resolveNext = resolve; }));
  const { rerender, unmount } = render(<OrderTermsMutationPanel caseNo={old.case_no} query={old} />);
  fireEvent.change(screen.getByLabelText('服務天數'), { target: { value: '2' } });
  const oldSignal = calculate.mock.calls[0][1]?.signal;
  expect(oldSignal?.aborted).toBe(false);
  fireEvent.change(screen.getByLabelText('約定服務開始日'), { target: { value: '2026-10-06' } });
  const newSignal = calculate.mock.calls[1][1]?.signal;
  expect(oldSignal?.aborted).toBe(true);
  expect(newSignal?.aborted).toBe(false);
  await act(async () => { resolveOld(precisionResult(['2026-10-01', '2026-10-02'])); });
  expect(previewButton()).toBeDisabled();
  await act(async () => { resolveNew(precisionResult(['2026-10-06', '2026-10-07'])); });
  expect(screen.getByText('沿用「休周日」：2026-10-06 ～ 2026-10-07，共 2 天')).toBeInTheDocument();
  expect(previewButton()).toBeEnabled();
  const next = { ...old, case_no: 'NEXT-TERMS', service_mode: '連續服務' as const };
  rerender(<OrderTermsMutationPanel caseNo={next.case_no} query={next} />);
  expect(newSignal?.aborted).toBe(true);
  fireEvent.change(screen.getByLabelText('服務天數'), { target: { value: '3' } });
  expect(calculate).toHaveBeenLastCalledWith({ case_no: next.case_no, actual_start_date: '2026-10-01',
    target_service_days: 3, service_mode: '連續服務' }, { signal: expect.any(AbortSignal) });
  const nextSignal = calculate.mock.calls[2][1]?.signal;
  unmount();
  expect(nextSignal?.aborted).toBe(true);
  await act(async () => { resolveNext(precisionResult(['2026-10-01', '2026-10-02', '2026-10-03'])); });
});

describe('Issue #337 empty service time', () => {
  it('saves every historical contract field directly without replacing existing dates or assignments', async () => {
    const pending = ['historical_pricing_original_payable_required'];
    const current = OrderTermsQuerySchema.parse({
      ...queryFixture(),
      service_data_locked: true,
      floor_fee_correction_available: true,
      historical_terms_correction_available: true,
      service_quantity_lock_reason: 'service_started_replacement_blocked',
      confirmed_service_dates: ['2026-10-01'],
      assignments: [{ assignment_id: 42, staff_id: 7, service_days: 1, service_dates: ['2026-10-01'] }],
    });
    const correctedTerms = {
      planned_start_date: '2026-10-02',
      service_days: 6,
      service_hours_per_day: 7.5,
      requires_cooking: current.terms.requires_cooking,
      floor_fee_ntd: 1200,
      service_time: { start_time: '22:00:00', end_time: '06:00:00', end_day_offset: 1 },
    };
    const refreshed = OrderTermsQuerySchema.parse({
      ...current,
      terms: correctedTerms,
      order_version: 4,
      client_finance_version: 5,
      historical_accounting_pending: pending,
    });
    const preview = vi.mocked(orderTermsMutationClient.preview).getMockImplementation()!;
    vi.mocked(orderTermsMutationClient.preview).mockImplementation(async (...args) => OrderTermsPreviewSchema.parse({
      ...await preview(...args), requires_formal_apply: true, historical_accounting_pending: pending,
    }));
    vi.mocked(orderTermsMutationClient.query).mockResolvedValueOnce(current).mockResolvedValueOnce(refreshed);
    vi.mocked(orderTermsMutationClient.apply).mockResolvedValue(OrderTermsReceiptSchema.parse({
      case_no: current.case_no, order_version: 4, scheduling_version: 2, scheduling_generation: 1,
      client_finance_version: 5, payroll_version: 5, lifecycle_status: '歷史訂單－服務完成',
      service_data_lock_formed: false, cancelled_assignment_ids: [], created_assignment_keys: [],
      official_service_day_count: 1, official_service_hours: 8, preview_fingerprint: 'a'.repeat(64),
    }));
    const calculate = vi.spyOn(schedulePrecisionClient, 'calculate');
    const onObserved = vi.fn();
    render(<OrderTermsMutationPanel caseNo={current.case_no} query={current} fromRegistry onObserved={onObserved} />);

    await screen.findByRole('button', { name: '儲存服務條件' });
    expect(screen.queryByRole('button', { name: /更正結案樓層費|解除鎖定/ })).not.toBeInTheDocument();
    for (const [label, value] of Object.entries({
      約定服務開始日: '2026-10-02', 服務天數: '6', 每日服務時數: '7.5',
      樓層加給: '1200', 每日開始時間: '22:00', 每日結束時間: '06:00', 結束時間是否跨日: '1',
    })) {
      const field = screen.getByLabelText(label);
      expect(field).toBeEnabled();
      fireEvent.change(field, { target: { value } });
    }
    expect(screen.queryByLabelText('替代日期排休方式')).not.toBeInTheDocument();
    expect(previewButton()).toBeEnabled();
    fireEvent.click(previewButton());

    await screen.findByText('服務條件已儲存並重新讀取確認；合約服務 6 日。');
    expect(screen.getByText('缺少可唯一辨識的原月嫂應付，該人差額待核對。')).toBeVisible();
    expect(calculate).not.toHaveBeenCalled();
    expect(orderTermsMutationClient.preview).toHaveBeenCalledExactlyOnceWith(current.case_no, { proposed_terms: correctedTerms }, expect.anything());
    expect(orderTermsMutationClient.apply).toHaveBeenCalledExactlyOnceWith(current.case_no, {
      proposed_terms: correctedTerms,
      expected_order_version: 3,
      expected_scheduling_version: 2,
      expected_client_finance_version: 4,
      expected_payroll_version: 5,
      preview_fingerprint: 'a'.repeat(64),
      requires_formal_apply: true,
      reason: '',
    }, { idempotencyKey: expect.any(String) });
    expect(orderTermsMutationClient.query).toHaveBeenCalledTimes(2);
    expect(onObserved).toHaveBeenCalledOnce();
  });

  it.each([
    {service_data_locked:true},
    {service_data_locked:false,floor_fee_correction_available:true},
  ])('only enables the floor fee in the explicit closed-service correction flow: %j', async (eligibility) => {
    const current={...queryFixture(),...eligibility};
    render(<OrderTermsMutationPanel caseNo={current.case_no} query={current} />);
    fireEvent.click(screen.getByRole('button', { name: '展開調整' }));
    expect(screen.getByRole('spinbutton',{name:'樓層加給'})).toBeDisabled();
    fireEvent.click(screen.getByRole('button',{name:'更正結案樓層費'}));
    expect(screen.getByRole('spinbutton',{name:'樓層加給'})).toBeEnabled();
    expect(screen.getByLabelText('約定服務開始日')).toBeDisabled();
    expect(screen.getByLabelText('服務天數')).toBeDisabled();
    fireEvent.change(screen.getByRole('spinbutton',{name:'樓層加給'}),{target:{value:'1200'}});
    fireEvent.click(screen.getByRole('button',{name:'儲存樓層費更正'}));
    await waitFor(()=>expect(orderTermsMutationClient.preview).toHaveBeenCalled());
    expect(vi.mocked(orderTermsMutationClient.preview).mock.calls[0][1]).toEqual({
      floor_fee_correction:true,proposed_terms:{...current.terms,floor_fee_ntd:1200},
    });
  });
  it('accepts an all-null tuple while rejecting a partial tuple', () => {
    const input = queryFixture().terms;
    expect(OrderTermsInputSchema.parse(input).service_time).toEqual(emptyTime);
    expect(OrderTermsInputSchema.safeParse({
      ...input,
      service_time: { ...emptyTime, start_time: '09:00:00' },
    }).success).toBe(false);
  });

  it('confirms the floor fee after the registry refresh updates the parent revision', async () => {
    const current = { ...queryFixture(), floor_fee_correction_available: true };
    const refreshed = {
      ...current, order_version: 4, client_finance_version: 5, payroll_version: 6,
      terms: { ...current.terms, floor_fee_ntd: 1200 },
    };
    const preview = vi.mocked(orderTermsMutationClient.preview).getMockImplementation()!;
    vi.mocked(orderTermsMutationClient.preview).mockImplementation(async (...args) => ({
      ...await preview(...args), requires_formal_apply: true,
    }));
    vi.mocked(orderTermsMutationClient.query).mockResolvedValueOnce(current).mockResolvedValue(refreshed);
    vi.mocked(orderTermsMutationClient.apply).mockResolvedValue(OrderTermsReceiptSchema.parse({
      case_no: current.case_no, order_version: 4, scheduling_version: 2, scheduling_generation: 1,
      client_finance_version: 5, payroll_version: 6, lifecycle_status: '歷史訂單－服務完成',
      service_data_lock_formed: false, cancelled_assignment_ids: [], created_assignment_keys: [],
      official_service_day_count: 0, official_service_hours: 0, preview_fingerprint: 'a'.repeat(64),
    }));
    let completeRefresh!: () => void;
    const onObserved = vi.fn(() => new Promise<void>((resolve) => { completeRefresh = resolve; }));
    const { rerender } = render(
      <OrderTermsMutationPanel caseNo={current.case_no} query={current} fromRegistry onObserved={onObserved} />,
    );

    fireEvent.click(await screen.findByRole('button', { name: '更正結案樓層費' }));
    fireEvent.change(screen.getByRole('spinbutton', { name: '樓層加給' }), { target: { value: '1200' } });
    fireEvent.change(screen.getByLabelText('條款變更原因'), { target: { value: '補登樓層費' } });
    fireEvent.click(await screen.findByRole('button', { name: '儲存樓層費更正' }));

    await waitFor(() => expect(onObserved).toHaveBeenCalledOnce());
    rerender(<OrderTermsMutationPanel caseNo={current.case_no} query={refreshed} fromRegistry onObserved={onObserved} />);
    await waitFor(() => expect(orderTermsMutationClient.query).toHaveBeenCalledTimes(3));
    expect(screen.getByText('服務條件已送出，尚未確認儲存結果。')).toBeVisible();
    expect(screen.queryByText(/服務條件已儲存並重新讀取確認/)).not.toBeInTheDocument();
    completeRefresh();
    await screen.findByText(/服務條件已儲存並重新讀取確認/);
    expect(screen.getByLabelText('樓層加給')).toHaveValue(1200);
  });

  it('reloads the complete service terms on a registry revision change and permits retry', async () => {
    const current = queryFixture();
    const registry = { ...current, scheduling_generation: 2 };
    const refreshed = { ...registry, terms: { ...current.terms, service_days: 6 } };
    vi.mocked(orderTermsMutationClient.query)
      .mockResolvedValueOnce(current)
      .mockRejectedValueOnce(new Error('無法讀取完整服務條件。'))
      .mockResolvedValueOnce(refreshed);
    const { rerender } = render(<OrderTermsMutationPanel caseNo={current.case_no} query={current} fromRegistry />);

    const days = await screen.findByLabelText('服務天數');
    expect(days).toHaveValue(5);
    rerender(<OrderTermsMutationPanel caseNo={current.case_no} query={registry} fromRegistry />);
    expect(await screen.findByRole('alert')).toHaveTextContent('無法讀取完整服務條件。');
    expect(days).toBeDisabled();
    expect(previewButton()).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: '重新讀取服務條件' }));
    await waitFor(() => expect(days).toHaveValue(6));
    expect(days).toBeEnabled();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(orderTermsMutationClient.query).toHaveBeenCalledTimes(3);
  });

  it('lets a date-only edit reach preview without inventing service times', async () => {
    const query = queryFixture();
    render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);

    fireEvent.change(screen.getByLabelText('約定服務開始日'), { target: { value: '2026-10-02' } });
    expect(previewButton()).toHaveProperty('disabled', false);
    fireEvent.click(previewButton());

    expect(await submittedTerms()).toEqual({ ...query.terms, planned_start_date: '2026-10-02' });
  });

  it('blocks a half-filled time tuple before sending preview', () => {
    const query = queryFixture();
    render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);

    fireEvent.click(screen.getByRole('button', { name: '展開調整' }));
    fireEvent.change(screen.getByLabelText('每日開始時間'), { target: { value: '09:00' } });

    expect(previewButton()).toHaveProperty('disabled', true);
    fireEvent.click(previewButton());
    expect(orderTermsMutationClient.preview).not.toHaveBeenCalled();
  });

  it('still calculates half-hour durations when time is filled', async () => {
    const query = queryFixture();
    render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);

    fireEvent.click(screen.getByRole('button', { name: '展開調整' }));
    fireEvent.change(screen.getByLabelText('每日開始時間'), { target: { value: '09:00' } });
    fireEvent.change(screen.getByLabelText('每日結束時間'), { target: { value: '13:30' } });
    fireEvent.click(screen.getByRole('button', { name: '採用建議時數' }));
    fireEvent.click(previewButton());

    const proposed = await submittedTerms();
    expect(proposed.service_hours_per_day).toBe(4.5);
    expect(proposed.service_time).toEqual({
      start_time: '09:00:00',
      end_time: '13:30:00',
      end_day_offset: 0,
    });
  });

  it('preserves saved hours and seconds during an unrelated edit', async () => {
    const query = queryFixture();
    query.terms.service_hours_per_day = 7.5;
    query.terms.service_time = {
      start_time: '09:00:30',
      end_time: '17:00:30',
      end_day_offset: 0,
    };
    render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);

    fireEvent.change(screen.getByLabelText('約定服務開始日'), { target: { value: '2026-10-02' } });
    fireEvent.click(previewButton());

    expect(await submittedTerms()).toEqual({ ...query.terms, planned_start_date: '2026-10-02' });
  });

  it('reads an all-null result back and permits another edit', async () => {
    const query = queryFixture();
    const refreshed = {
      ...query,
      order_version: 4,
      terms: { ...query.terms, planned_start_date: '2026-10-02' },
    };
    const onObserved = vi.fn();
    vi.mocked(orderTermsMutationClient.query).mockResolvedValue(refreshed);
    vi.mocked(orderTermsMutationClient.apply).mockResolvedValue(OrderTermsReceiptSchema.parse({
      case_no: query.case_no,
      order_version: 4,
      scheduling_version: 2,
      scheduling_generation: 1,
      client_finance_version: 4,
      payroll_version: 5,
      lifecycle_status: '洽談中',
      service_data_lock_formed: false,
      cancelled_assignment_ids: [],
      created_assignment_keys: [],
      official_service_day_count: 0,
      official_service_hours: 0,
      preview_fingerprint: 'a'.repeat(64),
    }));
    render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} onObserved={onObserved} />);

    fireEvent.change(screen.getByLabelText('約定服務開始日'), { target: { value: '2026-10-02' } });
    fireEvent.click(previewButton());
    expect(screen.queryByRole('button', { name: '確認儲存服務條件' })).not.toBeInTheDocument();

    await waitFor(() => expect(onObserved).toHaveBeenCalledTimes(1));
    expect(vi.mocked(orderTermsMutationClient.apply).mock.calls[0][1].proposed_terms.service_time).toEqual(emptyTime);
    expect(vi.mocked(orderTermsMutationClient.apply).mock.calls[0][1].reason).toBeUndefined();
    expect(vi.mocked(orderTermsMutationClient.apply).mock.calls[0][1].requires_formal_apply).toBe(false);
    expect(vi.mocked(orderTermsMutationClient.apply).mock.calls[0][2].idempotencyKey).toBeUndefined();
    expect(screen.getByLabelText('每日開始時間')).toHaveProperty('value', '');
    fireEvent.change(screen.getByLabelText('約定服務開始日'), { target: { value: '2026-10-03' } });
    expect(previewButton()).toHaveProperty('disabled', false);
  });
});


it('leaves cooking editing to BeClass and keeps locked quantities locked', async () => {
  const query = OrderTermsQuerySchema.parse({ ...queryFixture(), service_data_locked: true });
  render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);
  expect(screen.queryByLabelText('下廚料理需求')).not.toBeInTheDocument();
  expect(screen.getByLabelText('服務天數')).toBeDisabled();
  expect(previewButton()).toBeDisabled();
});

const orderedPolicies = [
  { identity_name: '非市民', client: { covered: 0, excess: 350 }, payroll: { covered: 0, excess: 320 }, subsidy_hours: '0', daily_subsidy_hours: '0' },
  { identity_name: '補助市民', client: { covered: 250, excess: 320 }, payroll: { covered: 250, excess: 320 }, subsidy_hours: '120', daily_subsidy_hours: '8' },
];

it.each([false, true])('saves real ordered pricing choices through preview, apply and readback (reverse=%s)', async reverse => {
  const fixture = queryFixture();
  const current = OrderTermsQuerySchema.parse({
    ...fixture, ordered_pricing_options: orderedPolicies,
    terms: { ...fixture.terms, service_days: 15, service_time: { start_time: '08:00:00', end_time: '16:00:00', end_day_offset: 0 } },
  });
  const observed = vi.fn();
  vi.mocked(orderTermsMutationClient.preview).mockImplementation(async (_caseNo, payload) => {
    const parsed = OrderTermsPreviewPayloadSchema.parse(payload);
    return OrderTermsPreviewSchema.parse({
      before: current.terms, after: { ...parsed.proposed_terms, service_day_quotas: parsed.proposed_terms.ordered_pricing_choices?.map(({ service_days, daily_hours }) => ({ service_days, daily_hours })) }, order_version: 3,
      scheduling_version: 2, scheduling_generation: 1, client_finance_version: 4, payroll_version: 5,
      scheduling: {}, client_finance_impact: { stage_plans: [{ amount: { amount: 2000 } }] },
      payroll_impact: { payroll: { total_payable: { amount: 1500 } } },
      lifecycle_impact: {}, requires_formal_apply: true, preview_fingerprint: 'a'.repeat(64),
    });
  });
  vi.mocked(orderTermsMutationClient.apply).mockImplementation(async (_caseNo, payload) => {
    const terms = payload.proposed_terms;
    vi.mocked(orderTermsMutationClient.query).mockResolvedValueOnce(OrderTermsQuerySchema.parse({
      ...current, order_version: 4, terms: { ...terms, service_day_quotas: terms.ordered_pricing_choices!.map(({service_days, daily_hours}) => ({service_days, daily_hours})) },
    }));
    return OrderTermsReceiptSchema.parse({
      case_no: current.case_no, order_version: 4, scheduling_version: 2, scheduling_generation: 1,
      client_finance_version: 4, payroll_version: 5, lifecycle_status: '洽談中',
      service_data_lock_formed: false, cancelled_assignment_ids: [], created_assignment_keys: [],
      official_service_day_count: 15, official_service_hours: 168, preview_fingerprint: 'a'.repeat(64),
    });
  });
  render(<OrderTermsMutationPanel caseNo={current.case_no} query={current} onObserved={observed} />);
  fireEvent.click(screen.getByRole('button', {name: '編輯服務方案'}));
  fireEvent.change(screen.getByLabelText('方案 A 計價政策'), {target: {value: '非市民'}});
  fireEvent.change(screen.getByLabelText('方案 A 總服務天數'), {target: {value: '3'}});
  fireEvent.change(screen.getByLabelText('方案 A 每日服務時數'), {target: {value: '24'}});
  fireEvent.click(screen.getByRole('button', {name: '新增服務方案'}));
  fireEvent.change(screen.getByLabelText('方案 B 計價政策'), {target: {value: '補助市民'}});
  fireEvent.change(screen.getByLabelText('方案 B 總服務天數'), {target: {value: '12'}});
  fireEvent.change(screen.getByLabelText('方案 B 每日服務時數'), {target: {value: '8'}});
  fireEvent.change(screen.getByLabelText('方案 B 客戶補助內時薪'), {target: {value: '275'}});
  expect(screen.getByLabelText('方案 B 月嫂補助內時薪')).toHaveValue(275);
  expect(screen.getByText('整案合計：15 天／168 小時')).toBeVisible();
  expect(screen.queryByLabelText('方案 A 客戶補助內時薪')).not.toBeInTheDocument();
  if (reverse) fireEvent.click(screen.getByLabelText('方案 B 上移'));
  fireEvent.click(screen.getByRole('button', {name: '預覽服務與計價'}));
  await screen.findByRole('button', {name: '確認並儲存'});
  expect(orderTermsMutationClient.apply).not.toHaveBeenCalled();
  const terms = await submittedTerms();
  expect(terms.service_days).toBe(15);
  expect(terms.service_hours_per_day).toBe(reverse ? 8 : 24);
  expect(terms.service_time).toEqual({ start_time: '08:00:00', end_time: reverse ? '16:00:00' : '08:00:00', end_day_offset: reverse ? 0 : 1 });
  const original = [
    { service_days: 3, daily_hours: '24', identity_name: '非市民', client: {covered: 0, excess: 350}, payroll: {covered: 0, excess: 320} },
    { service_days: 12, daily_hours: '8', identity_name: '補助市民', client: {covered: 275, excess: 320}, payroll: {covered: 275, excess: 320} },
  ];
  expect(terms.ordered_pricing_choices).toEqual(reverse ? [...original].reverse() : original);
  expect(terms).not.toHaveProperty('service_day_quotas');
  fireEvent.click(screen.getByRole('button', {name: '確認並儲存'}));
  await waitFor(() => expect(orderTermsMutationClient.apply).toHaveBeenCalledTimes(1));
  expect(vi.mocked(orderTermsMutationClient.apply).mock.calls[0][1].proposed_terms).toEqual(terms);
  await screen.findByText(/服務條件已儲存並重新讀取確認/);
});

it('does not invent policy choices or allow an incomplete saved quota to be silently overwritten', async () => {
  const fixture = queryFixture();
  const current = OrderTermsQuerySchema.parse({
    ...fixture, terms: { ...fixture.terms, service_day_quotas: [{service_days: 5, daily_hours: '8'}] },
  });
  vi.mocked(orderTermsMutationClient.query).mockResolvedValue(current);
  render(<OrderTermsMutationPanel caseNo={current.case_no} query={current} />);
  expect(screen.queryByRole('button', {name: '編輯服務方案'})).not.toBeInTheDocument();
  expect(screen.getByRole('button', {name: '儲存服務條件'})).toBeDisabled();
  expect(screen.getByText(/既有服務方案與條款不一致/)).toBeVisible();
});

it('keeps saved plans on ordinary edits and does not allow the started or closed case to bypass existing locks', async () => {
  const fixture = queryFixture();
  const choices = [
    { service_days: 2, daily_hours: '24', identity_name: '非市民', client: orderedPolicies[0].client, payroll: orderedPolicies[0].payroll },
    { service_days: 3, daily_hours: '8', identity_name: '補助市民', client: orderedPolicies[1].client, payroll: orderedPolicies[1].payroll },
  ];
  const current = OrderTermsQuerySchema.parse({
    ...fixture, ordered_pricing_options: orderedPolicies,
    terms: { ...fixture.terms, service_hours_per_day: 24, ordered_pricing_choices: choices,
      service_day_quotas: choices.map(({service_days,daily_hours}) => ({service_days,daily_hours})),
      service_time: {start_time: '08:00:00', end_time: '08:00:00', end_day_offset: 1} },
  });
  const dates = ['2026-10-01','2026-10-02','2026-10-03','2026-10-04','2026-10-05'];
  const started = OrderTermsQuerySchema.parse({...current, actual_start_date: dates[0], service_quantity_lock_reason: 'service_started',
    confirmed_service_dates: dates, assignments: [{assignment_id: 4, staff_id: 2, service_days: 5, service_dates: dates}] });
  const {unmount} = render(<OrderTermsMutationPanel caseNo={current.case_no} query={started} />);
  expect(screen.getByLabelText('方案 A 每日服務時數')).toBeDisabled();
  fireEvent.click(screen.getByRole('button', {name: '解除鎖定並修改'}));
  expect(screen.getByLabelText('方案 A 每日服務時數')).toBeEnabled();
  unmount();
  render(<OrderTermsMutationPanel caseNo={current.case_no} query={current} />);
  fireEvent.click(screen.getByRole('button', {name: '展開調整'}));
  fireEvent.change(screen.getByLabelText('每日開始時間'), {target: {value: '09:00'}});
  fireEvent.click(screen.getByRole('button', {name: '儲存服務條件'}));
  const terms = await submittedTerms();
  expect(terms.ordered_pricing_choices).toEqual(choices);
  expect(terms.service_time).toEqual({start_time: '09:00:00', end_time: '09:00:00', end_day_offset: 1});
});

it.each(['synced','conflict','manual_required'] as const)('surfaces %s in the terms apply result immediately and preserves legacy payload', async status=>{
  const current = queryFixture();
  const sync = {status, reason: status === 'synced' ? null : '原媒合區段未改寫，須人工處理',
    expected_service_dates:['2026-10-01','2026-10-02','2026-10-03','2026-10-04'],
    matching_service_dates:status==='synced' ? ['2026-10-01','2026-10-02','2026-10-03','2026-10-04'] : ['2026-10-01','2026-10-02','2026-10-03','2026-10-04','2026-10-05'],
    can_align:false,plan_id:8,plan_version:2,matching_segment_id:17};
  const fresh = OrderTermsQuerySchema.parse({...current, order_version:4,
    terms:{...current.terms,service_days:4}, matching_plan_sync: {...sync,status: status==='synced'?'unchanged':'stale'}});
  vi.mocked(orderTermsMutationClient.query).mockResolvedValue(fresh);
  vi.mocked(orderTermsMutationClient.apply).mockResolvedValue(OrderTermsReceiptSchema.parse({
    case_no:current.case_no,order_version:4,scheduling_version:2,scheduling_generation:1,client_finance_version:4,payroll_version:5,
    lifecycle_status:'洽談中',service_data_lock_formed:false,cancelled_assignment_ids:[],created_assignment_keys:[],
    official_service_day_count:0,official_service_hours:0,preview_fingerprint:'a'.repeat(64),matching_plan_sync:sync
  }));
  render(<OrderTermsMutationPanel caseNo={current.case_no} query={current}/>);
  fireEvent.change(screen.getByLabelText('服務天數'), {target:{value:'4'}});
  fireEvent.click(previewButton());
  await screen.findByText(/服務條件已儲存並重新讀取確認/);
  if(status==='synced') expect(screen.getByText(/已同步更新媒合方案區段至/)).toHaveTextContent('2026-10-01 ～ 2026-10-04');
  else {
    expect(screen.getByRole('alert',{name:'媒合方案日期同步'})).toHaveTextContent('原媒合區段未改寫');
    expect(screen.getByRole('button',{name:'前往調整媒合方案'})).toBeEnabled();
  }
  expect(await submittedTerms()).not.toHaveProperty('ordered_pricing_choices');
  expect(vi.mocked(orderTermsMutationClient.apply).mock.calls[0][1].proposed_terms.service_days).toBe(4);
});

it.each([
  ['confirmed_dates_mismatch', '前往確認服務日期', 'service'],
  ['order_dates_incomplete', '前往核對服務需求', 'intake'],
  ['signing_or_commitment_locked', '前往查看契約與簽署', 'contracts'],
  ['multi_caregiver_or_missing_segments', '前往調整媒合方案', 'recommendation'],
] as const)('routes the terms panel warning %s to %s in the workbench', (reason_code, label, work) => {
  const oldHash = window.location.hash;
  const query = queryFixture();
  const input = OrderTermsQuerySchema.parse({...query, matching_plan_sync:{
    status:'manual_required', reason:'測試後端阻擋原因', reason_code,
    expected_service_dates:['2026-10-01','2026-10-02'], matching_service_dates:['2026-10-03','2026-10-04'],
    can_align:false, plan_id:7, plan_version:1, matching_segment_id:8,
  }});
  try {
    render(<OrderTermsMutationPanel caseNo={input.case_no} query={input}/>);
    fireEvent.click(screen.getByRole('button',{name:label}));
    expect(window.location.hash).toBe(`#order-workbench-v2?case=${encodeURIComponent(input.case_no)}&work=${work}`);
    expect(orderTermsMutationClient.apply).not.toHaveBeenCalled();
  } finally {
    window.location.hash = oldHash;
  }
});

function adjustedShorteningQuery(reverse: boolean, mergedAcrossCut = false) {
  const selfPay = {service_days: 2, daily_hours: '13', identity_name: '非市民', client: orderedPolicies[0].client, payroll: orderedPolicies[0].payroll};
  const subsidized = {service_days: 2, daily_hours: '8', identity_name: '補助市民', client: orderedPolicies[1].client, payroll: orderedPolicies[1].payroll};
  const choices = reverse ? [subsidized, selfPay] : [selfPay, subsidized];
  const dates = ['2026-10-01','2026-10-02','2026-10-03','2026-10-04','2026-10-05'];
  const sourceDates = ['2026-10-01','2026-10-02','2026-10-03','2026-10-04'];
  const row = (service_date: string, hours: number) => ({ service_date, hours, assignment_id: 42, staff_id: 7 });
  const firstHours = Number(choices[0].daily_hours), secondHours = Number(choices[1].daily_hours);
  return OrderTermsQuerySchema.parse({
    ...queryFixture(), actual_start_date: dates[0], service_quantity_lock_reason: 'service_started',
    terms: { ...queryFixture().terms, service_days: 4, service_hours_per_day: firstHours, ordered_pricing_choices: choices,
      service_day_quotas: choices.map(({service_days, daily_hours}) => ({service_days, daily_hours})) },
    ordered_pricing_options: orderedPolicies, confirmed_service_dates: sourceDates,
    assignments: [{assignment_id: 42, staff_id: 7, service_days: 5, service_dates: dates}],
    adjusted_service_source_days_required: true,
    adjusted_service_source_days: [
      { source_date: sourceDates[0], source_day_hours: firstHours, physical_days: [row(dates[0], firstHours)] },
      { source_date: sourceDates[1], source_day_hours: firstHours, physical_days: [row(dates[1], firstHours)] },
      { source_date: sourceDates[2], source_day_hours: secondHours, physical_days: [row(dates[2], 4),row(dates[3], secondHours-4)] },
      { source_date: sourceDates[3], source_day_hours: secondHours, physical_days: mergedAcrossCut
        ? [row(dates[3], 4), row(dates[4], secondHours-4)] : [row(dates[4], secondHours)] },
    ],
  });
}

it.each([false, true])('shortens the adjusted ordered plan to three contractual and four physical dates (reverse=%s)', async reverse => {
  const query = adjustedShorteningQuery(reverse);
  const choices = [query.terms.ordered_pricing_choices![0],
    {...query.terms.ordered_pricing_choices![1], service_days:1}];
  const dates = query.assignments![0].service_dates!.slice(0,4);
  const revised = {...query, order_version:4, scheduling_version:3, scheduling_generation:2,
    terms:{...query.terms,service_days:3,ordered_pricing_choices:choices,
      service_day_quotas:choices.map(({service_days,daily_hours})=>({service_days,daily_hours}))},
    confirmed_service_dates: dates, confirmed_service_date_version:2,
    assignments:[{assignment_id:43,staff_id:7,service_days:4,service_dates:dates}],
    adjusted_service_source_days:query.adjusted_service_source_days!.slice(0,3).map(source=>({
      ...source, physical_days:source.physical_days.map(day=>({...day,assignment_id:43})),
    })),
  };
  const ordinaryPreview = vi.mocked(orderTermsMutationClient.preview).getMockImplementation()!;
  vi.mocked(orderTermsMutationClient.preview).mockImplementation(async (...args) => ({
    ...await ordinaryPreview(...args), before:query.terms, requires_formal_apply:true,
  }));
  vi.mocked(orderTermsMutationClient.query).mockResolvedValue(revised);
  vi.mocked(orderTermsMutationClient.apply).mockResolvedValue(OrderTermsReceiptSchema.parse({
    case_no:query.case_no,order_version:4,scheduling_version:3,scheduling_generation:2,
    client_finance_version:4,payroll_version:5,lifecycle_status:'服務中',service_data_lock_formed:false,
    cancelled_assignment_ids:[42],created_assignment_keys:['replacement'],
    official_service_day_count:4,official_service_hours:choices.reduce((sum,item)=>sum+item.service_days*Number(item.daily_hours),0),
    preview_fingerprint:'a'.repeat(64),
  }));
  render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);
  fireEvent.click(screen.getByRole('button', {name: '解除鎖定並修改'}));
  fireEvent.change(screen.getByLabelText('服務天數'), {target:{value:'3'}});
  expect(screen.getByText('約定服務天數', {exact:true})).toBeVisible();
  expect(screen.getByText('實際班次日數', {exact:true})).toBeVisible();
  expect(screen.getByText('4 天', {exact:true})).toBeVisible();
  expect(screen.getByRole('button', {name:'服務日期 2026-10-04'})).toBeDisabled();
  expect(screen.getByRole('button', {name:'服務日期 2026-10-05'})).toBeDisabled();
  expect(screen.getByLabelText('方案 A 每日服務時數')).toBeDisabled();
  const preview = screen.getByRole('button',{name:'預覽服務條件與排班'});
  expect(preview).toBeEnabled();
  fireEvent.click(preview);
  await screen.findByRole('button',{name:'確認並儲存'});
  expect(vi.mocked(orderTermsMutationClient.preview).mock.calls[0][1]).toMatchObject({
    allow_started_service_change: true, replacement_service_dates: dates,
    replacement_allocations: [{assignment_id:42,service_days:4,service_dates:dates}],
    proposed_terms: {service_days:3, ordered_pricing_choices:[query.terms.ordered_pricing_choices![0],
       {...query.terms.ordered_pricing_choices![1], service_days:1}]},
  });
  expect(orderTermsMutationClient.apply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'確認並儲存'}));
  await waitFor(()=>expect(orderTermsMutationClient.apply).toHaveBeenCalledTimes(1));
  expect(vi.mocked(orderTermsMutationClient.apply).mock.calls[0][1]).toMatchObject({
    expected_order_version:3,expected_scheduling_version:2,expected_client_finance_version:4,expected_payroll_version:5,
    replacement_service_dates:dates, replacement_allocations:[{assignment_id:42,service_days:4,service_dates:dates}],
    proposed_terms:{service_days:3,ordered_pricing_choices:choices},
  });
  await screen.findByRole('button',{name:'解除鎖定並修改'});
  expect(screen.queryByText(/條款已套用，但正式回讀失敗/)).not.toBeInTheDocument();
  expect(orderTermsMutationClient.query).toHaveBeenCalledTimes(1);
});

it('blocks an adjusted merge spanning retained and removed source days instead of dropping only part of a physical day', () => {
  const query = adjustedShorteningQuery(false, true);
  render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);
  fireEvent.click(screen.getByRole('button', {name:'解除鎖定並修改'}));
  fireEvent.change(screen.getByLabelText('服務天數'), {target:{value:'3'}});
  expect(screen.getByRole('button',{name:'預覽服務條件與排班'})).toBeDisabled();
  expect(screen.getByText(/切開已合併的班次/)).toBeVisible();
  expect(orderTermsMutationClient.preview).not.toHaveBeenCalled();
});

it('does not guess a source prefix when an adjusted schedule has no verified map', () => {
  const query = {...adjustedShorteningQuery(false), adjusted_service_source_days: null};
  render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);
  fireEvent.click(screen.getByRole('button', {name:'解除鎖定並修改'}));
  expect(screen.getByLabelText('服務天數')).toBeDisabled();
  expect(screen.getByRole('button',{name:'預覽服務條件與排班'})).toBeDisabled();
  expect(screen.getByText(/缺少完整原服務日對照/)).toBeVisible();
  expect(orderTermsMutationClient.preview).not.toHaveBeenCalled();
});
