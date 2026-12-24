// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
import { schedulePrecisionClient } from '../../../../../../../api/scheduling/schedule_precision_client';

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

it('saves 15 to 10 service days from the registry and reads back the replacement', async () => {
  const fixture = queryFixture();
  const registry = { ...fixture, terms: { ...fixture.terms, service_days: 15 } };
  const originalDates = Array.from({ length: 15 }, (_, index) => `2026-10-${String(index + 1).padStart(2, '0')}`);
  const dates = originalDates.slice(0, 10);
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
    terms: { ...current.terms, service_days: 10 },
    confirmed_service_dates: dates,
    confirmed_service_date_version: 2,
    assignments: [{ assignment_id: 43, staff_id: 7, service_days: 10 }],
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
    official_service_day_count: 10, official_service_hours: 80, preview_fingerprint: 'a'.repeat(64),
  }));
  const calculate = vi.spyOn(schedulePrecisionClient, 'calculate').mockResolvedValue({
    actual_start_date: dates[0], actual_end_date: dates[9], target_service_days: 10, total_calendar_days: 10,
    actual_work_days_count: 10, rest_days_count: 0, national_holidays_found: [], total_estimated_salary: null,
    weekly_stats: [],
    day_by_day: dates.map((date, index) => ({ date, day_num: index + 1, is_work_day: true, is_rest_day: false, holiday_name: null })),
  });

  render(<OrderTermsMutationPanel caseNo={registry.case_no} query={registry} fromRegistry />);
  expect(screen.queryByLabelText('服務天數')).not.toBeInTheDocument();
  const days = await screen.findByLabelText('服務天數');
  expect(days).toHaveValue(15);
  fireEvent.change(days, { target: { value: '10' } });

  expect(screen.getByRole('group', { name: '重新排班' })).toBeInTheDocument();
  expect(previewButton()).toBeDisabled();
  fireEvent.change(screen.getByLabelText('替代日期排休方式'), { target: { value: '連續服務' } });
  expect(previewButton()).toBeDisabled();
  fireEvent.change(screen.getByLabelText('指派 42 新服務天數'), { target: { value: '10' } });
  expect(previewButton()).toBeEnabled();
  fireEvent.click(screen.getByRole('button', { name: '試算替代日期（選用）' }));
  await screen.findByText(/替代服務日期（10 天）/);
  expect(calculate).toHaveBeenCalledWith({ case_no: registry.case_no, actual_start_date: dates[0],
    target_service_days: 10, service_mode: '連續服務' });
  fireEvent.click(previewButton());

  await screen.findByText('服務條件已儲存並重新讀取確認；合約服務 10 日。');
  const replacement = {
    proposed_terms: refreshed.terms,
    replacement_service_dates: dates,
    replacement_allocations: [{ assignment_id: 42, service_days: 10 }],
  };
  expect(orderTermsMutationClient.preview).toHaveBeenCalledWith(registry.case_no, replacement, expect.anything());
  expect(orderTermsMutationClient.apply).toHaveBeenCalledExactlyOnceWith(registry.case_no, expect.objectContaining({
    ...replacement, expected_order_version: 3, expected_scheduling_version: 2, requires_formal_apply: true,
  }), { idempotencyKey: expect.any(String) });
  expect(orderTermsMutationClient.query).toHaveBeenCalledTimes(2);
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
    expect(screen.getByRole('spinbutton', { name: '樓層加給' })).toHaveValue(1200);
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

    fireEvent.change(screen.getByLabelText('每日開始時間'), { target: { value: '09:00' } });

    expect(previewButton()).toHaveProperty('disabled', true);
    fireEvent.click(previewButton());
    expect(orderTermsMutationClient.preview).not.toHaveBeenCalled();
  });

  it('still calculates half-hour durations when time is filled', async () => {
    const query = queryFixture();
    render(<OrderTermsMutationPanel caseNo={query.case_no} query={query} />);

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
