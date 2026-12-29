import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrderServiceDatesPanel } from '../../../../../../../components/OrderServiceDatesPanel';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { serviceDatesNeedCompletion } from '../../../../../../../adapters/orders/service_date_start_flow';
import type { ActualStartPreview } from '../../../../../../../api/orders/order_actual_start_client';
import { ServiceDateConfirmationQueryViewSchema, type ServiceDateAdjustmentQuery } from '../../../../../../../api/orders/order_mutation_schemas';

const mocks = vi.hoisted(() => ({ getStart: vi.fn(), getCalendar: vi.fn(), getDates: vi.fn(), calculate: vi.fn(),
  previewStart: vi.fn(), applyStart: vi.fn(), previewDates: vi.fn(), applyDates: vi.fn(), holidayQuery: vi.fn(),
  previewAdjustment: vi.fn(), applyAdjustment: vi.fn(), queryLegacyCorrection: vi.fn(), applyLegacyCorrection: vi.fn() }));
vi.mock('../../../../../../../api/scheduling/holiday_client', () => ({ holidayClient: { query: mocks.holidayQuery } }));
vi.mock('../../../../../../../api/orders/order_query_client', () => ({ ordersQueryClient: { getActualStart: mocks.getStart, getOrderCalendarDetail: mocks.getCalendar } }));
vi.mock('../../../../../../../api/orders/order_actual_start_client', () => ({ orderActualStartClient: { preview: mocks.previewStart, apply: mocks.applyStart } }));
vi.mock('../../../../../../../api/orders/order_mutation_client', () => ({
  ordersMutationClient: { getServiceDates: mocks.getDates, previewServiceDates: mocks.previewDates, applyServiceDates: mocks.applyDates },
  previewServiceDateAdjustment: mocks.previewAdjustment, applyServiceDateAdjustment: mocks.applyAdjustment,
}));
vi.mock('../../../../../../../api/scheduling/schedule_precision_client', () => ({ schedulePrecisionClient: { calculate: mocks.calculate } }));
vi.mock('../../../../../../../api/orders/official_service_date_correction_client', () => ({ officialServiceDateCorrectionClient: {
  query: mocks.queryLegacyCorrection, apply: mocks.applyLegacyCorrection,
} }));

const CASE = 'ISSUE-335';
const fp = 'a'.repeat(64);
let actual: string | null;
let orderVersion: number;
let confirmedVersion: number | null;
let confirmedDates: string[];
let serviceMode: string;
const days = (start: string, count: number) => Array.from({ length: count }, (_, i) => new Date(Date.parse(`${start}T00:00:00Z`) + i * 86400000).toISOString().slice(0, 10));
async function waitForSelectedDates(expected: string[]) {
  await waitFor(() => {
    const summary = screen.getByLabelText('此次選定服務日期摘要');
    expect(summary).toHaveTextContent(expected[0]);
    expect(summary).toHaveTextContent(expected.at(-1)!);
    expect(summary).toHaveTextContent(`${expected.length} / 3 天`);
  });
}

function expectCalendarSelection(expected: string[]) {
  const calendar = within(screen.getByLabelText('服務日期選擇'));
  const visibleMonth = () => {
    const [, year, month] = calendar.getByRole('heading', { level: 3 }).textContent!.match(/(\d{4}) 年 (\d+) 月/)!;
    return Number(year) * 12 + Number(month) - 1;
  };
  const originalMonth = visibleMonth();
  const showMonth = (month: number) => {
    const difference = month - visibleMonth();
    for (let index = 0; index < Math.abs(difference); index++) {
      fireEvent.click(calendar.getByRole('button', { name: difference > 0 ? '下一個月' : '上一個月' }));
    }
    expect(visibleMonth()).toBe(month);
  };
  for (const month of new Set(expected.map(date => Number(date.slice(0, 4)) * 12 + Number(date.slice(5, 7)) - 1))) {
    showMonth(month);
    const selected = calendar.getAllByRole('button', { pressed: true }).map(button => button.querySelector('time')!.dateTime);
    expect(selected).toEqual(expected.filter(date => Number(date.slice(0, 4)) * 12 + Number(date.slice(5, 7)) - 1 === month));
  }
  showMonth(originalMonth);
}

const datesQuery = () => ({ case_no: CASE, order_version: orderVersion, scheduling_version: 0,
  contracted_service_days: 3, suggested_dates: [], selectable_dates: days(actual ?? '2026-10-01', 33), current_version: confirmedVersion,
  current_dates: confirmedDates, bound_staff: [], arrangement_pending: false });
const startQuery = () => ({ case_no: CASE, current_actual_start_date: actual, planned_start_date: '2026-10-01', service_data_locked: false,
  order_version: orderVersion, scheduling_version: null, scheduling_generation: null, client_finance_version: null, payroll_version: null, has_formal_assignments: false });
const startCandidate = (date: string): ActualStartPreview => ({ operation: 'date_only', case_no: CASE, before_actual_start_date: actual,
  after_actual_start_date: date, order_version: orderVersion, scheduling_version: null, scheduling_generation: null,
  client_finance_version: null, payroll_version: null, preview_fingerprint: fp });
const result = (start: string) => ({ actual_start_date: start, actual_end_date: days(start, 3)[2], target_service_days: 3,
  total_calendar_days: 3, actual_work_days_count: 3, rest_days_count: 0, national_holidays_found: [], total_estimated_salary: null,
  weekly_stats: [], day_by_day: days(start, 3).map((date, i) => ({ date, day_num: i + 1, is_work_day: true, is_rest_day: false, holiday_name: null })) });

beforeEach(() => {
  Object.values(mocks).forEach((mock) => mock.mockReset());
  mocks.holidayQuery.mockResolvedValue({ holidays: [] });
  orderMutationFlowStore.clearAll(); actual = null; orderVersion = 1; confirmedVersion = null; confirmedDates = []; serviceMode = '連續服務';
  mocks.getStart.mockImplementation(async () => startQuery());
  mocks.getCalendar.mockImplementation(async () => ({ case_no: CASE, service_mode: serviceMode }));
  mocks.getDates.mockImplementation(async () => datesQuery());
  mocks.calculate.mockImplementation(async ({ actual_start_date }) => result(actual_start_date));
  mocks.previewStart.mockImplementation(async (_case, { new_actual_start_date }) => startCandidate(new_actual_start_date));
  mocks.applyStart.mockImplementation(async (_case, payload) => {
    if (payload.expected_order_version !== orderVersion) throw new ApiHttpError(409, 'order_version_conflict', '案件已更新');
    actual = payload.new_actual_start_date; orderVersion++;
    return { operation: 'date_only', case_no: CASE, actual_start_date: actual, order_version: orderVersion,
      scheduling_version: null, scheduling_generation: null, client_finance_version: null, payroll_version: null, preview_fingerprint: fp, changed: true };
  });
  mocks.previewDates.mockImplementation(async (_case, { service_dates }) => {
    if (service_dates.some((date: string) => !datesQuery().selectable_dates.includes(date))) throw new Error('outside range');
    return { case_no: CASE, order_version: orderVersion, scheduling_version: 0, current_version: confirmedVersion,
      service_dates, weeks: [], preview_fingerprint: fp };
  });
  mocks.applyDates.mockImplementation(async (_case, payload) => {
    if (payload.expected_order_version !== orderVersion) throw new ApiHttpError(409, 'stale_preview', '案件已更新');
    confirmedDates = payload.service_dates; confirmedVersion = (confirmedVersion ?? 0) + 1;
    return { case_no: CASE, confirmed_version: confirmedVersion, order_version: orderVersion, scheduling_version: 0,
      service_dates: confirmedDates, preview_fingerprint: fp };
  });
});

describe('Step 5 國定假日個別出勤', () => {
  const holiday = '2026-10-02';
  const calendarRow = { holiday_date: holiday, holiday_name: '測試節日', is_double_pay_default: true };
  function calculateHoliday({ actual_start_date, custom_holiday_rest_dates = [] }: { actual_start_date: string; custom_holiday_rest_dates?: string[] }) {
    const rest = custom_holiday_rest_dates.includes(holiday);
    const selected = days(actual_start_date, rest ? 4 : 3).filter(date => !rest || date !== holiday);
    return { ...result(actual_start_date), actual_end_date: selected.at(-1),
      national_holidays_found: [{ date: holiday, name: '測試節日', is_worked: !rest }],
      day_by_day: days(actual_start_date, rest ? 4 : 3).map((date, index) => ({
        date, day_num: index + 1, is_work_day: selected.includes(date), is_rest_day: !selected.includes(date),
        holiday_name: date === holiday ? '測試節日' : null,
      })),
    };
  }
  it('已保存假日休假在首次載入可見，改週休保留休假，改上班只預覽不寫入', async () => {
    actual = '2026-10-01'; confirmedVersion = 1; confirmedDates = ['2026-10-01', '2026-10-03', '2026-10-04'];
    mocks.holidayQuery.mockResolvedValue({ holidays: [calendarRow] });
    mocks.calculate.mockImplementation(async request => calculateHoliday(request));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    const group = await screen.findByRole('radiogroup', { name: `${holiday} 測試節日出勤` });
    expect(within(group).getByRole('radio', { name: '休假' })).toBeChecked();
    expect(mocks.calculate).not.toHaveBeenCalled();
    expect(orderMutationFlowStore.getServiceDatesDraft(CASE)?.selectedDates).toEqual(confirmedDates);
    fireEvent.click(screen.getByRole('button', { name: '無固定週休' }));
    await waitFor(() => expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({
      custom_rest_weekdays: [], custom_holiday_rest_dates: [holiday],
    }), expect.objectContaining({ signal: expect.any(AbortSignal) })));
    await waitForSelectedDates(confirmedDates);
    fireEvent.click(within(await screen.findByRole('radiogroup', { name: `${holiday} 測試節日出勤` })).getByRole('radio', { name: '上班' }));
    await waitForSelectedDates(days(actual, 3));
    expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_holiday_rest_dates: [] }), expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(screen.getByRole('button', { name: `服務日期 ${holiday}` })).toHaveAttribute('aria-pressed', 'true');
    expect(mocks.previewDates).not.toHaveBeenCalled(); expect(mocks.applyDates).not.toHaveBeenCalled(); expect(mocks.applyStart).not.toHaveBeenCalled();
  });
  it('無保存日期以明確空休假清單精算，假日改休假即更新日曆', async () => {
    mocks.calculate.mockImplementation(async request => calculateHoliday(request));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    const group = await screen.findByRole('radiogroup', { name: `${holiday} 測試節日出勤` });
    expect(within(group).getByRole('radio', { name: '上班' })).toBeChecked();
    expect(mocks.calculate).toHaveBeenCalledWith(expect.objectContaining({ custom_holiday_rest_dates: [] }), expect.objectContaining({ signal: expect.any(AbortSignal) }));
    fireEvent.click(within(group).getByRole('radio', { name: '休假' }));
    await waitForSelectedDates(['2026-10-01', '2026-10-03', '2026-10-04']);
    expect(screen.getByRole('button', { name: `服務日期 ${holiday}` })).toHaveAttribute('aria-pressed', 'false');
    expect(mocks.applyDates).not.toHaveBeenCalled();
  });
  it('固定週休日恰逢國定假日不誤判為人工休假，取消固定週休後仍按上班試算', async () => {
    const saturday = '2026-10-03';
    actual = '2026-10-01'; confirmedVersion = 1; confirmedDates = ['2026-10-01', '2026-10-02', '2026-10-04'];
    serviceMode = '休周六';
    mocks.holidayQuery.mockResolvedValue({ holidays: [{ ...calendarRow, holiday_date: saturday }] });
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    const group = await screen.findByRole('radiogroup', { name: `${saturday} 測試節日出勤` });
    expect(within(group).getByRole('radio', { name: '上班' })).toBeChecked();
    expect(screen.getByText('（依固定週休仍放假）')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '無固定週休' }));
    await waitForSelectedDates(days(actual, 3));
    expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_rest_weekdays: [], custom_holiday_rest_dates: [] }), expect.objectContaining({ signal: expect.any(AbortSignal) }));
  });
  it('簽約前日期重新確認可調假日，不觸發實際開始日操作', async () => {
    confirmedVersion = 1; confirmedDates = ['2026-10-01', '2026-10-03', '2026-10-04'];
    mocks.holidayQuery.mockResolvedValue({ holidays: [calendarRow] });
    mocks.calculate.mockImplementation(async request => calculateHoliday(request));
    render(<OrderServiceDatesPanel caseNo={CASE} plannedDateReconfirmation coordinatedStart />);
    const group = await screen.findByRole('radiogroup', { name: `${holiday} 測試節日出勤` });
    expect(within(group).getByRole('radio', { name: '休假' })).toBeChecked();
    fireEvent.click(within(group).getByRole('radio', { name: '上班' }));
    await waitForSelectedDates(days('2026-10-01', 3));
    expect(mocks.previewStart).not.toHaveBeenCalled(); expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(mocks.previewDates).not.toHaveBeenCalled(); expect(mocks.applyDates).not.toHaveBeenCalled();
  });
  it.each(['locked', 'formal'] as const)('既有 %s 守門仍不能以假日按鈕改正式日期', async protection => {
    actual = '2026-10-01'; confirmedVersion = 1; confirmedDates = ['2026-10-01', '2026-10-03', '2026-10-04'];
    mocks.holidayQuery.mockResolvedValue({ holidays: [calendarRow] });
    mocks.getStart.mockImplementation(async () => ({ ...startQuery(), service_data_locked: protection === 'locked', has_formal_assignments: protection === 'formal' }));
    mocks.getDates.mockImplementation(async () => ({ ...datesQuery(), ...(protection === 'formal' ? { effective_service_dates: confirmedDates } : {}) }));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitForSelectedDates(confirmedDates);
    expect(screen.queryByRole('radiogroup', { name: `${holiday} 測試節日出勤` })).not.toBeInTheDocument();
    expect(mocks.calculate).not.toHaveBeenCalled(); expect(mocks.applyDates).not.toHaveBeenCalled();
  });
  it('切換案件時中斷舊假日重算，舊結果不覆蓋新案件日曆', async () => {
    mocks.calculate.mockImplementation(async request => calculateHoliday(request));
    const panel = render(<OrderServiceDatesPanel caseNo={CASE} />);
    const group = await screen.findByRole('radiogroup', { name: `${holiday} 測試節日出勤` });
    let finish!: (value: ReturnType<typeof calculateHoliday>) => void;
    let signal!: AbortSignal;
    mocks.calculate.mockImplementationOnce((_request, options) => {
      signal = options.signal;
      return new Promise(resolve => { finish = resolve; });
    });
    fireEvent.click(within(group).getByRole('radio', { name: '休假' }));
    await waitFor(() => expect(signal).toBeDefined());
    const newCase = 'ANOTHER-CASE';
    mocks.getDates.mockResolvedValue({ ...datesQuery(), case_no: newCase, current_version: 2, current_dates: days('2026-10-01', 3) });
    mocks.getStart.mockResolvedValue({ ...startQuery(), case_no: newCase });
    mocks.getCalendar.mockResolvedValue({ case_no: newCase, service_mode: '連續服務' });
    panel.rerender(<OrderServiceDatesPanel caseNo={newCase} />);
    await waitFor(() => expect(orderMutationFlowStore.getServiceDatesDraft(newCase)?.selectedDates).toEqual(days('2026-10-01', 3)));
    expect(signal.aborted).toBe(true);
    await act(async () => finish(calculateHoliday({ actual_start_date: '2026-10-01', custom_holiday_rest_dates: [holiday] })));
    expect(orderMutationFlowStore.getServiceDatesDraft(newCase)?.selectedDates).toEqual(days('2026-10-01', 3));
    expect(mocks.applyDates).not.toHaveBeenCalled();
  });
});

describe('步驟 5 已儲存服務日期偏離原訂排休', () => {
  const first = '2027-06-28';
  const standard = days(first, 5);
  const deviated = [...standard.slice(0, 4), '2027-07-04'];
  const notice = '目前顯示為先前儲存的人工調整日期，與原訂『週休二日』預設排休不同。';
  const action = '依原訂服務方式重算';

  function setup(saved: string[], locked = false, planned = false, holidayDates: string[] = []) {
    confirmedVersion = 2; confirmedDates = saved; actual = planned ? null : first;
    mocks.getDates.mockImplementation(async () => ({
      ...datesQuery(), contracted_service_days: 5, selectable_dates: days(first, 33),
    }));
    mocks.getStart.mockImplementation(async () => ({
      ...startQuery(), planned_start_date: first, current_actual_start_date: planned ? null : first, service_data_locked: locked,
    }));
    mocks.getCalendar.mockResolvedValue({ case_no: CASE, original_service_type: '週休二日', service_mode: '週休2日' });
    mocks.holidayQuery.mockResolvedValue({ holidays: holidayDates.map(holiday_date => ({ holiday_date, holiday_name: '國定假日', is_double_pay_default: true })) });
    mocks.calculate.mockImplementation(async () => ({
      ...result(first), target_service_days: 5, actual_end_date: standard.at(-1),
      total_calendar_days: 5, actual_work_days_count: 5,
      day_by_day: standard.map((date, index) => ({ date, day_num: index + 1, is_work_day: true, is_rest_day: false, holiday_name: null })),
    }));
  }

  it('保留已確認的人工日期，按重算只顯示標準日期建議而不保存', async () => {
    setup(deviated);
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    expect(await screen.findByText(notice)).toBeInTheDocument();
    expectCalendarSelection(deviated);
    expect(mocks.calculate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: action }));
    await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2027-07-02'));
    expectCalendarSelection(standard);
    expect(mocks.calculate).toHaveBeenCalledExactlyOnceWith({ case_no: CASE, actual_start_date: first, target_service_days: 5, service_mode: '週休2日', custom_holiday_rest_dates: [] }, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(screen.queryByText(notice)).not.toBeInTheDocument();
    expect(mocks.previewDates).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
    expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(confirmedDates).toEqual(deviated);
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '儲存服務日期' }));
    expect(await screen.findByText('服務日期已確認。')).toBeInTheDocument();
    expect(confirmedDates).toEqual(standard);
    expect(mocks.applyDates).toHaveBeenCalledExactlyOnceWith(CASE, expect.objectContaining({ service_dates: standard }), expect.anything());
    expect(mocks.applyStart).not.toHaveBeenCalled();
  });

  it.each([
    { saved: standard, holidayDates: [] },
    { saved: [...standard.slice(0, 4), '2027-07-05'], holidayDates: ['2027-07-02'] },
  ])('標準日期（含跨月國定假日）一致時不顯示偏離提示', async ({ saved, holidayDates }) => {
    setup(saved, false, false, holidayDates);
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('5 / 5 天'));
    await waitFor(() => expect(mocks.holidayQuery).toHaveBeenCalledWith({ from_date: first, to_date: saved.at(-1) }, expect.objectContaining({ signal: expect.any(AbortSignal) })));
    expectCalendarSelection(saved);
    expect(screen.queryByText(notice)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: action })).not.toBeInTheDocument();
    expect(mocks.calculate).not.toHaveBeenCalled();
  });

  it('原訂與現行服務方式不同時，以原訂模式和假日核對並向後端重算', async () => {
    const continuousDates = [...standard.slice(0, 4), '2027-07-03'];
    const originalDates = [...standard.slice(0, 4), '2027-07-05'];
    setup(continuousDates, false, false, ['2027-07-02']);
    mocks.getCalendar.mockResolvedValue({ case_no: CASE, original_service_type: '週休二日', service_mode: '連續服務' });
    mocks.calculate.mockImplementation(async () => ({
      ...result(first), target_service_days: 5, actual_end_date: originalDates.at(-1),
      total_calendar_days: 8, actual_work_days_count: 5, rest_days_count: 3,
      day_by_day: days(first, 8).map((date, index) => ({ date, day_num: index + 1,
        is_work_day: originalDates.includes(date), is_rest_day: !originalDates.includes(date),
        holiday_name: date === '2027-07-02' ? '國定假日' : null })),
    }));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    fireEvent.click(await screen.findByRole('button', { name: action }));
    await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2027-07-05'));
    expectCalendarSelection(originalDates);
    expect(mocks.calculate).toHaveBeenCalledExactlyOnceWith({ case_no: CASE, actual_start_date: first, target_service_days: 5, service_mode: '週休2日', custom_holiday_rest_dates: ['2027-07-02'] }, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
  });

  it('已有指派但無正式逐日班表、日期仍可編輯時保留重算入口', async () => {
    setup(deviated);
    mocks.getStart.mockImplementation(async () => ({
      ...startQuery(), current_actual_start_date: first, planned_start_date: first, has_formal_assignments: true,
    }));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    expect(await screen.findByRole('button', { name: action })).toBeEnabled();
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeEnabled();
  });

  it('已鎖定正式服務資料時不提供重算按鈕', async () => {
    setup(deviated, true);
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await screen.findByText('服務資料已鎖定，目前只能查看正式日期。');
    expect(screen.queryByRole('button', { name: action })).not.toBeInTheDocument();
    expect(mocks.calculate).not.toHaveBeenCalled();
  });

  it('待確認的保存流程出現時不允許重新精算', async () => {
    setup(deviated);
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    expect(await screen.findByRole('button', { name: action })).toBeInTheDocument();
    act(() => { orderMutationFlowStore.setServiceDatesApplyPending(CASE); });
    expect(await screen.findByText('正在確認服務日期，請等候結果。')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: action })).not.toBeInTheDocument();
    expect(mocks.calculate).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
  });

  it('無法查詢完整國定假日時不推測偏離，且不阻擋原本儲存', async () => {
    setup(deviated);
    mocks.holidayQuery.mockImplementation(async query => {
      if (query.from_date === first && query.to_date === deviated.at(-1)) throw new Error('calendar unavailable');
      return { holidays: [] };
    });
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(mocks.holidayQuery).toHaveBeenCalledWith({ from_date: first, to_date: deviated.at(-1) }, expect.anything()));
    expect(screen.queryByRole('button', { name: action })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeEnabled();
    expect(mocks.calculate).not.toHaveBeenCalled();
  });

  it('跨案件切換時中止舊假日比對，不覆蓋新案件的提示及草稿', async () => {
    setup(deviated);
    let resolveOld!: (value: { holidays: [] }) => void;
    let oldSignal: AbortSignal | undefined;
    mocks.holidayQuery.mockImplementation(async (query, options) => {
      if (query.from_date === first && query.to_date === deviated.at(-1) && !oldSignal) {
        oldSignal = options.signal;
        return new Promise<{ holidays: [] }>(resolve => { resolveOld = resolve; });
      }
      return { holidays: [] };
    });
    const view = render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(oldSignal).toBeDefined());
    mocks.getDates.mockResolvedValue({ ...datesQuery(), case_no: 'OTHER', contracted_service_days: 5,
      current_dates: deviated, selectable_dates: days(first, 33) });
    mocks.getStart.mockResolvedValue({ ...startQuery(), case_no: 'OTHER', current_actual_start_date: first, planned_start_date: first });
    mocks.getCalendar.mockResolvedValue({ case_no: 'OTHER', original_service_type: '週休二日', service_mode: '週休2日' });
    view.rerender(<OrderServiceDatesPanel caseNo="OTHER" />);
    expect(await screen.findByText(notice)).toBeInTheDocument();
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => resolveOld({ holidays: [] }));
    expect(screen.getByRole('button', { name: action })).toBeInTheDocument();
    expect(orderMutationFlowStore.getServiceDatesDraft('OTHER')?.selectedDates).toEqual(deviated);
    expect(mocks.calculate).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
  });

  it('簽約前自訂日期重確認仍可重算，且不啟動實際開始日預覽', async () => {
    setup(deviated, false, true);
    render(<OrderServiceDatesPanel caseNo={CASE} coordinatedStart plannedDateReconfirmation />);
    fireEvent.click(await screen.findByRole('button', { name: action }));
    await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2027-07-02'));
    expectCalendarSelection(standard);
    expect(mocks.previewStart).not.toHaveBeenCalled();
    expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeEnabled();
  });
});

function setupAdjustedDates(kind: 'merge' | 'split') {
  actual = '2026-10-01'; confirmedVersion = 3;
  const hours = kind === 'merge' ? 4 : 8;
  const original = days(actual, 3);
  const adjusted = days(actual, kind === 'merge' ? 2 : 4);
  const staff = [{ staff_id: 3, staff_name: '陳月嫂' }];
  const normalDay = (service_date: string) => ({ service_date, staff_id: 3, hours_override: null, service_hours: hours });
  const override = kind === 'merge' ? 8 : 4;
  const rows: ServiceDateAdjustmentQuery['days'] = adjusted.map((date, index) => index < (kind === 'merge' ? 1 : 2)
    ? { ...normalDay(date), hours_override: override, service_hours: override } : normalDay(date));
  confirmedDates = adjusted;
  const next = days('2026-10-15', 3);
  const reset = { service_dates: next, contracted_daily_hours: hours };
  mocks.getDates.mockImplementation(async () => ({
    ...datesQuery(), date_adjustment: {
      staff, contracted_daily_hours: hours, total_hours: hours * 3,
      days: confirmedVersion === 3 ? rows : next.map(normalDay),
      pairs: confirmedVersion === 3 ? [{ receipt_id: 8, removed: original.map(normalDay), inserted: rows }] : [],
      first_schedule_days: confirmedVersion === 3 ? original.map(normalDay) : [],
    } satisfies ServiceDateAdjustmentQuery,
  }));
  mocks.previewStart.mockImplementation(async (_case, { new_actual_start_date }) => ({
    ...startCandidate(new_actual_start_date), service_date_adjustment_reset: { ...reset, confirmed_version: 3 },
  }));
  const normalApply = mocks.applyStart.getMockImplementation()!;
  mocks.applyStart.mockImplementation(async (...args) => {
    const receipt = await normalApply(...args);
    confirmedDates = next; confirmedVersion = 9;
    return { ...receipt, service_date_adjustment_reset: { ...reset, confirmed_version: 9 } };
  });
  return { next, hours };
}

const resetAction = '取消合併／分裂結果並重新排班';
async function openResetPreview() {
  const startInput = await screen.findByLabelText('實際開始日');
  await waitFor(() => expect(startInput).toHaveValue('2026-10-01'));
  fireEvent.change(startInput, { target: { value: '2026-10-15' } });
  return screen.findByRole('button', { name: resetAction });
}

it.each(['merge', 'split'] as const)('已有 %s 調整時只確認後端重排一次，回讀後可重新調整', async kind => {
  const { next, hours } = setupAdjustedDates(kind);
  render(<OrderServiceDatesPanel caseNo={CASE} officeScheduleStaff={[{ staff_id: 3, staff_name: '陳月嫂' }]} />);
  expect(await screen.findAllByText(/小時・月嫂跟客戶自行協調/)).toHaveLength(kind === 'merge' ? 1 : 2);
  const confirmReset = await openResetPreview();
  expect(screen.getByText(`重排後為 3 天，每天 ${hours} 小時。`)).toBeInTheDocument();
  for (const name of ['採用新建議', '保留人工選日並重新核對', '儲存服務日期', '儲存實際開始日', '儲存班表', '合併或分裂日期']) {
    expect(screen.queryByRole('button', { name })).not.toBeInTheDocument();
  }
  expect(mocks.calculate).not.toHaveBeenCalled();
  expect(mocks.applyStart).not.toHaveBeenCalled();
  fireEvent.click(confirmReset);
  await screen.findByText('實際開始日及重排服務日期已儲存。');
  expect(mocks.applyStart).toHaveBeenCalledExactlyOnceWith(CASE, expect.objectContaining({
    operation: 'date_only', expected_order_version: 1, preview_fingerprint: fp, reset_service_date_adjustments: true,
  }), { idempotencyKey: expect.any(String) });
  expect(mocks.previewDates).not.toHaveBeenCalled();
  expect(mocks.applyDates).not.toHaveBeenCalled();
  await waitForSelectedDates(next);
  expectCalendarSelection(next);
  expect(screen.queryByText(/小時・月嫂跟客戶自行協調/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '合併或分裂日期' }));
  const editor = within(screen.getByRole('group', { name: '合併或分裂日期' }));
  expect(editor.getByRole('button', { name: `服務日期 ${next[0]}` })).toBeEnabled();
});

it('分段服務日曆依正式回傳逐日工時顯示，不把後段 8 小時套成前段 13 小時', async () => {
  actual = '2027-05-03';
  confirmedVersion = 3;
  confirmedDates = days(actual, 60).filter(day => day !== '2027-06-09' && new Date(day + 'T00:00:00Z').getUTCDay() !== 0).slice(0, 44);
  mocks.getDates.mockImplementation(async () => ({
    ...datesQuery(), contracted_service_days: 44, selectable_dates: days(actual!, 75),
    date_adjustment: {
      staff: [], contracted_daily_hours: 13, total_hours: 472, nominal_daily_hours: [...Array(24).fill(13), ...Array(20).fill(8)],
      days: confirmedDates.map((service_date, index) => ({ service_date, staff_id: null, hours_override: null, service_hours: index < 24 ? 13 : 8 })),
      pairs: [], first_schedule_days: [],
    } satisfies ServiceDateAdjustmentQuery,
  }));
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  expect(await screen.findByText('44 日・472 小時')).toBeInTheDocument();
  const calendar = within(screen.getByLabelText('服務日期選擇'));
  expect(calendar.getByRole('button', { name: '服務日期 ' + confirmedDates[23] })).toHaveTextContent('13h');
  if (confirmedDates[24].slice(0, 7) !== confirmedDates[23].slice(0, 7)) fireEvent.click(calendar.getByRole('button', { name: '下一個月' }));
  expect(calendar.getByRole('button', { name: '服務日期 ' + confirmedDates[24] })).toHaveTextContent('8h');
});

it('分段服務日曆選日時以服務日順序套用 owner 提供的時數，休假不消耗段天數', async () => {
  actual = '2026-10-01';
  mocks.getDates.mockImplementation(async () => ServiceDateConfirmationQueryViewSchema.parse({
    ...datesQuery(), date_adjustment: {
      staff: [], days: [], pairs: [], first_schedule_days: [], total_hours: 0,
      contracted_daily_hours: 13, nominal_daily_hours: [13, 13, 8],
    },
  }));
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  await waitForSelectedDates(['2026-10-01', '2026-10-02', '2026-10-03']);
  expect(screen.getByRole('button', { name: '服務日期 2026-10-03' })).toHaveTextContent('8h');
  fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-02' }));
  fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-04' }));
  expect(screen.getByRole('button', { name: '服務日期 2026-10-03' })).toHaveTextContent('13h');
  expect(screen.getByRole('button', { name: '服務日期 2026-10-04' })).toHaveTextContent('8h');
});

it('分段服務重排保留總時數並驗證正式回讀時數，錯誤回讀只重試讀取不重寫', async () => {
  const { next, hours } = setupAdjustedDates('merge');
  const nominal_daily_hours = [4, 4, 8];
  let incorrectReadback = true;
  const originalDatesQuery = mocks.getDates.getMockImplementation()!;
  mocks.getDates.mockImplementation(async (...args) => {
    const query = await originalDatesQuery(...args);
    const adjustment = query.date_adjustment;
    return { ...query, date_adjustment: { ...adjustment, total_hours: 16, nominal_daily_hours,
      days: adjustment.days.map((day: ServiceDateAdjustmentQuery['days'][number], index: number) =>
        index === adjustment.days.length - 1 && (confirmedVersion === 3 || !incorrectReadback) ? { ...day, service_hours: 8 } : day) } };
  });
  const preview = mocks.previewStart.getMockImplementation()!;
  mocks.previewStart.mockImplementation(async (...args) => {
    const value = await preview(...args);
    return { ...value, service_date_adjustment_reset: { ...value.service_date_adjustment_reset, nominal_daily_hours } };
  });
  const apply = mocks.applyStart.getMockImplementation()!;
  mocks.applyStart.mockImplementation(async (...args) => {
    const value = await apply(...args);
    return { ...value, service_date_adjustment_reset: { ...value.service_date_adjustment_reset, nominal_daily_hours } };
  });
  render(<OrderServiceDatesPanel caseNo={CASE} officeScheduleStaff={[{ staff_id: 3, staff_name: '陳月嫂' }]} />);
  expect(await screen.findByText('2 日・16 小時')).toBeInTheDocument();
  const confirmReset = await openResetPreview();
  expect(screen.getByText('重排後為 3 天，共 16 小時。')).toBeInTheDocument();
  expect(screen.queryByText(`重排後為 3 天，每天 ${hours} 小時。`)).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: '服務日期 ' + next[0] })).toBeDisabled();
  expect(screen.getByRole('button', { name: '服務日期 ' + next[0] })).toHaveTextContent('4h');
  expect(screen.getByRole('button', { name: '服務日期 ' + next[2] })).toHaveTextContent('8h');
  fireEvent.click(confirmReset);
  const retry = await screen.findByRole('button', { name: '讀取重排結果' });
  expect(screen.queryByText('實際開始日及重排服務日期已儲存。')).not.toBeInTheDocument();
  incorrectReadback = false;
  fireEvent.click(retry);
  await screen.findByText('實際開始日及重排服務日期已儲存。');
  expect(mocks.applyStart).toHaveBeenCalledTimes(1);
  expect(screen.getByText('3 日・16 小時')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: '服務日期 ' + next[2] })).toHaveTextContent('8h');
});

it('重排預覽過期時保留原日期且要求重新核對', async () => {
  setupAdjustedDates('merge');
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  const confirmReset = await openResetPreview();
  orderVersion++;
  fireEvent.click(confirmReset);
  expect(await screen.findByRole('alert')).toHaveTextContent('案件已更新');
  expect(screen.queryByRole('button', { name: resetAction })).not.toBeInTheDocument();
  expect(actual).toBe('2026-10-01');
  expect(confirmedVersion).toBe(3);
  expect(mocks.applyDates).not.toHaveBeenCalled();
});

it('重排回應遺失時回讀跳號後的正式版本，不重送已完成操作', async () => {
  setupAdjustedDates('merge');
  const applyReset = mocks.applyStart.getMockImplementation()!;
  mocks.applyStart.mockImplementationOnce(async (...args) => {
    await applyReset(...args);
    throw new Error('network lost');
  });
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  fireEvent.click(await openResetPreview());
  fireEvent.click(await screen.findByRole('button', { name: '讀取重排結果' }));
  await screen.findByText('實際開始日及重排服務日期已儲存。');
  expect(mocks.applyStart).toHaveBeenCalledTimes(1);
  expect(mocks.applyDates).not.toHaveBeenCalled();
});

it('重排恢復送出遇到剛完成的原操作，採用正式回讀且沿用原冪等鍵', async () => {
  setupAdjustedDates('merge');
  const applyReset = mocks.applyStart.getMockImplementation()!;
  mocks.applyStart.mockRejectedValueOnce(new Error('response lost'))
    .mockImplementationOnce(async (...args) => {
      await applyReset(...args);
      throw new ApiHttpError(409, 'order_version_conflict', '原操作已完成');
    });
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  fireEvent.click(await openResetPreview());
  fireEvent.click(await screen.findByRole('button', { name: '讀取重排結果' }));
  await screen.findByText('實際開始日及重排服務日期已儲存。');
  expect(mocks.applyStart).toHaveBeenCalledTimes(2);
  expect(mocks.applyStart.mock.calls[1]).toEqual(mocks.applyStart.mock.calls[0]);
  expect(mocks.applyDates).not.toHaveBeenCalled();
});

it('排班前建議跳過假日，人工選假日上班後可保存並保留到重新開啟', async () => {
  actual = '2026-10-01';
  mocks.holidayQuery.mockResolvedValue({ holidays: [{ holiday_date: '2026-10-02', holiday_name: '測試國定假日', is_double_pay_default: false }] });
  mocks.calculate.mockImplementation(async ({ actual_start_date }) => ({ ...result(actual_start_date), actual_end_date: '2026-10-04',
    day_by_day: days('2026-10-01', 4).map((date, index) => ({ date, day_num: index + 1, is_work_day: date !== '2026-10-02', is_rest_day: date === '2026-10-02', holiday_name: date === '2026-10-02' ? '測試國定假日' : null })) }));
  const view = render(<OrderServiceDatesPanel caseNo={CASE} />);
  await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('3 / 3 天'));
  await screen.findByText('測試國定假日');
  const holiday = screen.getByRole('button', { name: '服務日期 2026-10-02' });
  expect(holiday).toHaveAttribute('aria-pressed', 'false');
  fireEvent.click(holiday);
  fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-04' }));
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '儲存服務日期' })); });
  await screen.findByText('服務日期已確認。');
  expect(confirmedDates).toEqual(['2026-10-01', '2026-10-02', '2026-10-03']);
  const calculationCount = mocks.calculate.mock.calls.length;
  view.unmount();
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  await waitForSelectedDates(confirmedDates);
  await screen.findByText('測試國定假日');
  expect(screen.getByRole('button', { name: '服務日期 2026-10-02' })).toHaveAttribute('aria-pressed', 'true');
  expect(mocks.calculate).toHaveBeenCalledTimes(calculationCount);
});

it('等到讀回同一回執的日期、月嫂和時數才顯示日期調整完成', async () => {
  const first = { service_date: '2026-10-01', staff_id: 3, hours_override: null, service_hours: 4 };
  const second = { ...first, service_date: '2026-10-02' };
  const merged = { ...first, service_date: '2026-10-04', hours_override: 8, service_hours: 8 } satisfies ServiceDateAdjustmentQuery['days'][number];
  const staff = [{ staff_id: 3, staff_name: '陳月嫂' }];
  let actualDays: ServiceDateAdjustmentQuery['days'] = [first, second];
  let scheduleVersion = 5;
  actual = first.service_date;
  mocks.getDates.mockImplementation(async () => ({
    ...datesQuery(), scheduling_version: scheduleVersion, contracted_service_days: 2,
    effective_service_dates: actualDays.map(day => day.service_date), bound_staff: staff,
    date_adjustment: { days: actualDays, staff, pairs: [], total_hours: 8, contracted_daily_hours: 4, first_schedule_days: [] },
  }));
  mocks.getStart.mockImplementation(async () => ({ ...startQuery(), scheduling_version: scheduleVersion, has_formal_assignments: true }));
  mocks.previewAdjustment.mockResolvedValue({
    order_version: 1, scheduling_version: 5, confirmed_version: null, preview_fingerprint: fp,
    removed: [first, second], inserted: [merged],
  });
  mocks.applyAdjustment.mockResolvedValue({ receipt_id: 42, scheduling_version: 6, confirmed_version: null });
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  fireEvent.click(await screen.findByRole('button', { name: '合併或分裂日期' }));
  const adjust = within(screen.getByRole('group', { name: '合併或分裂日期' }));
  fireEvent.click(adjust.getByRole('button', { name: '服務日期 2026-10-01' }));
  fireEvent.click(adjust.getByRole('button', { name: '服務日期 2026-10-02' }));
  fireEvent.change(adjust.getByLabelText('套用日期'), { target: { value: merged.service_date } });
  fireEvent.change(adjust.getByLabelText('服務月嫂'), { target: { value: '3' } });
  fireEvent.click(adjust.getByRole('button', { name: '儲存日期調整' }));

  const readAgain = await adjust.findByRole('button', { name: '重新讀取調整結果' });
  expect(adjust.getByRole('alert')).toHaveTextContent('42');
  expect(screen.queryByText('服務日期調整已儲存')).not.toBeInTheDocument();
  expect(adjust.queryByRole('button', { name: '儲存日期調整' })).not.toBeInTheDocument();
  orderVersion = 2;
  scheduleVersion = 6;
  actualDays = [{ ...merged, staff_id: 7 }];
  fireEvent.click(readAgain);
  await waitFor(() => expect(adjust.getByRole('button', { name: '重新讀取調整結果' })).toBeEnabled());
  expect(screen.queryByText('服務日期調整已儲存')).not.toBeInTheDocument();
  actualDays = [merged];
  fireEvent.click(adjust.getByRole('button', { name: '重新讀取調整結果' }));
  await screen.findByText('服務日期調整已儲存');
  expect(mocks.applyAdjustment).toHaveBeenCalledTimes(1);
});

it('完工且有帳務更正擋關時仍可透過純日期操作分裂', async () => {
  const source = { service_date: '2026-10-01', staff_id: 3, hours_override: null, service_hours: 8 };
  const first = { ...source, service_date: '2026-10-03', hours_override: 4, service_hours: 4 } satisfies ServiceDateAdjustmentQuery['days'][number];
  const second = { ...first, service_date: '2026-10-04' };
  const staff = [{ staff_id: 3, staff_name: '陳月嫂' }];
  let actualDays: ServiceDateAdjustmentQuery['days'] = [source];
  let scheduleVersion = 5;
  mocks.queryLegacyCorrection.mockImplementation(async () => ({
    case_no: CASE, order_status: '訂單完成', monetary_change_blocker: true, monetary_blockers: [],
    assignments: [{ assignment_id: 81, staff_id: 3, service_dates: actualDays.map(day => day.service_date) }],
  }));
  mocks.getDates.mockImplementation(async () => ({
    ...datesQuery(), scheduling_version: scheduleVersion, contracted_service_days: 1,
    effective_service_dates: actualDays.map(day => day.service_date), bound_staff: staff,
    date_adjustment: { days: actualDays, staff, pairs: [], total_hours: 8, contracted_daily_hours: 8, first_schedule_days: [] },
  }));
  mocks.getStart.mockImplementation(async () => ({ ...startQuery(), scheduling_version: scheduleVersion, has_formal_assignments: true }));
  mocks.previewAdjustment.mockResolvedValue({
    order_version: 1, scheduling_version: 5, confirmed_version: null, preview_fingerprint: fp,
    removed: [source], inserted: [first, second],
  });
  mocks.applyAdjustment.mockImplementation(async () => {
    orderVersion = 2;
    scheduleVersion = 6;
    actualDays = [first, second];
    return { receipt_id: 43, scheduling_version: 6, confirmed_version: null };
  });
  render(<OrderServiceDatesPanel caseNo={CASE} completedCorrection />);
  fireEvent.click(await screen.findByRole('button', { name: '合併或分裂日期' }));
  const adjust = within(await screen.findByRole('group', { name: '合併或分裂日期' }));
  fireEvent.click(adjust.getByRole('button', { name: '服務日期 2026-10-01' }));
  for (const [index, day] of [first, second].entries()) {
    fireEvent.change(adjust.getByLabelText(`第${index + 1}天日期`), { target: { value: day.service_date } });
    fireEvent.change(adjust.getByLabelText(`第${index + 1}天服務月嫂`), { target: { value: '3' } });
  }
  fireEvent.click(adjust.getByRole('button', { name: '儲存日期調整' }));
  await screen.findByText('服務日期調整已儲存');
  expect(screen.getByLabelText('目前實際排班摘要')).toHaveTextContent('2 日・8 小時');
  expect(mocks.applyAdjustment).toHaveBeenCalledTimes(1);
  expect(mocks.applyLegacyCorrection).not.toHaveBeenCalled();
});

async function input(date: string, firstServiceDate = date) {
  await waitFor(() => expect(screen.getByLabelText('實際開始日')).toHaveValue('2026-10-01'));
  await waitFor(() => expect(screen.getByLabelText('實際開始日')).toBeEnabled());
  fireEvent.change(screen.getByLabelText('實際開始日'), { target: { value: date } });
  await waitFor(() => expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ actual_start_date: date }), expect.objectContaining({ signal: expect.any(AbortSignal) })));
  await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent(firstServiceDate));
}

it('calculates an empty calendar without writing and saves the unchanged default start through the owner flow', async () => {
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('3 / 3 天'));
  expect(actual).toBeNull();
  expect(mocks.applyStart).not.toHaveBeenCalled();
  expect(mocks.applyDates).not.toHaveBeenCalled();
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '儲存服務日期' })); });
  await screen.findByText('服務日期已確認。');
  expect(actual).toBe('2026-10-01');
  expect(confirmedDates).toEqual(days('2026-10-01', 3));
  expect(mocks.applyStart).toHaveBeenCalledTimes(1);
});

it('preserves saved manual dates on first read while still confirming a missing actual start when explicitly saved', async () => {
  confirmedDates = ['2026-10-01', '2026-10-03', '2026-10-06']; confirmedVersion = 2;
  render(<OrderServiceDatesPanel caseNo={CASE} />);
  await waitForSelectedDates(confirmedDates);
  expect(mocks.calculate).not.toHaveBeenCalled();
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '儲存服務日期' })); });
  await screen.findByText('服務日期已確認。');
  expect(actual).toBe('2026-10-01');
  expect(confirmedDates).toEqual(['2026-10-01', '2026-10-03', '2026-10-06']);
});
async function confirm() {
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: '儲存服務日期' })); });
}

describe('#335 direct start input and existing writer integration', () => {
  it('對照原始服務方式勾選星期立即重排，人工確認才保存日期，重開不保存星期選項', async () => {
    mocks.getCalendar.mockResolvedValue({ case_no: CASE, service_mode: null, original_service_type: '休五、日' });
    mocks.calculate.mockImplementation(async ({ actual_start_date, custom_rest_weekdays }) => {
      const selected = days(actual_start_date, 30).filter((value) => !custom_rest_weekdays.includes((new Date(value + 'T00:00:00Z').getUTCDay() + 6) % 7)).slice(0, 3);
      return { ...result(actual_start_date), actual_end_date: selected[2], day_by_day: selected.map((date, i) => ({ date, day_num: i + 1, is_work_day: true, is_rest_day: false, holiday_name: null })) };
    });
    const view = render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(screen.getByLabelText('原訂服務方式')).toHaveTextContent('休五、日'));
    expect(mocks.calculate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('checkbox', { name: '星期五' }));
    fireEvent.click(screen.getByRole('checkbox', { name: '星期日' }));
    await waitFor(() => expect(mocks.calculate).toHaveBeenLastCalledWith({ case_no: CASE,
      actual_start_date: '2026-10-01', target_service_days: 3, service_mode: '休五、日', custom_rest_weekdays: [4, 6], custom_holiday_rest_dates: [] }, expect.objectContaining({ signal: expect.any(AbortSignal) })));
    await waitFor(() => expect(screen.getByRole('button', { name: '服務日期 2026-10-05' })).toHaveAttribute('aria-pressed', 'true'));
    expect(screen.getByRole('button', { name: '服務日期 2026-10-02' })).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByRole('button', { name: '服務日期 2026-10-04' })).toHaveAttribute('aria-pressed', 'false');
    expect(mocks.applyStart).not.toHaveBeenCalled(); expect(mocks.applyDates).not.toHaveBeenCalled();
    await confirm();
    await screen.findByText('服務日期已確認。');
    expect(mocks.applyDates.mock.calls[0][1].service_dates).toEqual(['2026-10-01', '2026-10-03', '2026-10-05']);
    expect(mocks.applyDates.mock.calls[0][1]).not.toHaveProperty('custom_rest_weekdays');
    view.unmount();
    const calls = mocks.calculate.mock.calls.length;
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitForSelectedDates(confirmedDates);
    expect(screen.getByLabelText('原訂服務方式')).toHaveTextContent('休五、日');
    expect(screen.getByRole('checkbox', { name: '星期五' })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: '星期日' })).not.toBeChecked();
    expect(mocks.calculate).toHaveBeenCalledTimes(calls);
  });

  it('七天全休會停止計算及確認，不提交保存', async () => {
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(screen.getByLabelText('實際開始日')).toHaveValue('2026-10-01'));
    for (const label of ['星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日']) {
      fireEvent.click(screen.getByRole('checkbox', { name: label }));
    }
    await screen.findByText('不能將每週七天全部設為休假，請保留至少一天服務日。');
    expect(mocks.applyDates).not.toHaveBeenCalled(); expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeDisabled();
    expect(mocks.calculate.mock.calls.every(([request]) => (request.custom_rest_weekdays?.length ?? 0) < 7)).toBe(true);
  });

  it('快速變更休假星期時，較晚返回的舊建議不能覆蓋新日曆或恢复舊預覽', async () => {
    let resolve!: (value: ReturnType<typeof result>) => void;
    mocks.calculate.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(screen.getByLabelText('實際開始日')).toHaveValue('2026-10-01'));
    fireEvent.click(screen.getByRole('checkbox', { name: '星期五' }));
    await waitFor(() => expect(mocks.calculate).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('checkbox', { name: '星期日' }));
    await waitForSelectedDates(days('2026-10-01', 3));
    await act(async () => resolve(result('2026-10-15')));
    expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2026-10-01');
    expect(screen.getByRole('checkbox', { name: '星期五' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '星期日' })).toBeChecked();
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeEnabled();
    expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
  });

  it.each(['2026-09-28', '2026-10-15', '2026-10-31'])('自動以 %s 試算，核對前零寫入，保存後用新版本接續並可重新開啟', async (date) => {
    const onObserved = vi.fn();
    const view = render(<OrderServiceDatesPanel caseNo={CASE} onObserved={onObserved} />);
    await input(date);
    expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ actual_start_date: date }), expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent(days(date, 3)[2]);
    expect(screen.getByRole('button', { name: `服務日期 ${date}` })).toHaveAttribute('aria-pressed', 'true');
    expect(mocks.applyStart).not.toHaveBeenCalled(); expect(mocks.applyDates).not.toHaveBeenCalled();
    await confirm();
    await screen.findByText('服務日期已確認。');
    expect(mocks.applyStart).toHaveBeenCalledTimes(1);
    expect(mocks.applyDates).toHaveBeenCalledWith(CASE, expect.objectContaining({ expected_order_version: 2, service_dates: days(date, 3) }), expect.anything());
    const calculations = mocks.calculate.mock.calls.length;
    view.unmount(); render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(screen.getByLabelText('實際開始日')).toHaveValue(date));
    await waitForSelectedDates(days(date, 3));
    expectCalendarSelection(days(date, 3));
    expect(mocks.calculate).toHaveBeenCalledTimes(calculations);
    expect(onObserved).toHaveBeenCalled();
  });

  it('人工換日立即更新選定完工；開始日改變保留人工選日直到明確採用新建議', async () => {
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28');
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-09-30' }));
    fireEvent.click(screen.getByRole('button', { name: '下一個月' }));
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-02' }));
    expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2026-10-02');
    fireEvent.change(screen.getByLabelText('實際開始日'), { target: { value: '2026-10-15' } });
    await screen.findByRole('button', { name: '採用新建議' });
    expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2026-09-28');
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '採用新建議' }));
    expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2026-10-17');
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeEnabled();
  });

  it('單獨更正開始日後重新讀取仍要求核對舊人工選日，並可採用新建議', async () => {
    const view = render(<OrderServiceDatesPanel caseNo={CASE} />);
    await input('2026-09-28');
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-09-30' }));
    fireEvent.click(screen.getByRole('button', { name: '下一個月' }));
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-02' }));
    fireEvent.change(screen.getByLabelText('實際開始日'), { target: { value: '2026-10-15' } });
    await screen.findByRole('button', { name: '採用新建議' });
    fireEvent.click(screen.getByRole('button', { name: '儲存實際開始日' }));
    await screen.findByText('實際開始日已儲存；服務日期尚未儲存。');
    view.unmount();
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    const adopt = await screen.findByRole('button', { name: '採用新建議' });
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeDisabled();
    fireEvent.click(adopt);
    expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2026-10-17');
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeEnabled();
  });

  it('開始日成功而服務日期 Preview 失敗，關閉重開保留部分結果並接續，開始日只保存一次', async () => {
    mocks.previewDates.mockRejectedValueOnce(new Error('服務日期核對暫時失敗'));
    const view = render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28'); await confirm();
    await screen.findByText(/實際開始日已保存，服務日期尚未完成/);
    view.unmount(); render(<OrderServiceDatesPanel caseNo={CASE} />);
    await screen.findByText(/服務日期尚未完成，請接續核對保存/);
    await confirm(); await screen.findByText('服務日期已確認。');
    expect(mocks.applyStart).toHaveBeenCalledTimes(1); expect(mocks.applyDates).toHaveBeenCalledTimes(1);
  });

  it('開始日已保存但回應遺失，先查詢結果再接續，不重送已成功的開始日', async () => {
    mocks.applyStart.mockImplementationOnce(async (_case, payload) => { actual = payload.new_actual_start_date; orderVersion++; throw new Error('network lost'); });
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28'); await confirm();
    fireEvent.click(await screen.findByRole('button', { name: '讀取開始日結果並接續保存' }));
    await screen.findByText('服務日期已確認。');
    expect(mocks.applyStart).toHaveBeenCalledTimes(1);
  });

  it('服務日期保存成功但回讀失敗，只重新讀取服務日期，不重送任一寫入', async () => {
    const normalApply = mocks.applyDates.getMockImplementation()!;
    mocks.applyDates.mockImplementationOnce(async (...args) => {
      const receipt = await normalApply(...args); mocks.getDates.mockRejectedValueOnce(new Error('read unavailable')); return receipt;
    });
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28'); await confirm();
    fireEvent.click(await screen.findByRole('button', { name: '只重新讀取服務日期結果' }));
    await screen.findByText('服務日期已確認。');
    expect(mocks.applyStart).toHaveBeenCalledTimes(1); expect(mocks.applyDates).toHaveBeenCalledTimes(1);
  });

  it('核對後他人修改 Orders，拒絕開始日保存且不提交服務日期', async () => {
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28');
    orderVersion++;
    await confirm();
    await screen.findByText(/已重新讀取正式資料/); expect(mocks.applyDates).not.toHaveBeenCalled(); expect(actual).toBeNull();
    expect(screen.getByLabelText('實際開始日')).toHaveValue('2026-09-28');
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeDisabled();
  });

  it('延遲 D1 試算不能覆蓋 D2，且輸入清空即停用舊核對', async () => {
    let resolve!: (value: ReturnType<typeof result>) => void;
    mocks.calculate.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(screen.getByLabelText('實際開始日')).toHaveValue('2026-10-01'));
    fireEvent.change(screen.getByLabelText('實際開始日'), { target: { value: '2026-09-28' } });
    await waitFor(() => expect(mocks.calculate).toHaveBeenCalledTimes(1));
    fireEvent.change(screen.getByLabelText('實際開始日'), { target: { value: '2026-10-15' } });
    await waitForSelectedDates(days('2026-10-15', 3));
    await act(async () => resolve(result('2026-09-28')));
    expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2026-10-15');
    fireEvent.change(screen.getByLabelText('實際開始日'), { target: { value: '' } });
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeDisabled();
  });

  it('精算超出既有範圍時明示原因，不能靜默裁掉日期或寫入', async () => {
    mocks.calculate.mockImplementation(async ({ actual_start_date }) => actual_start_date === '2026-09-28'
      ? { ...result(actual_start_date), day_by_day: result('2026-12-20').day_by_day }
      : result(actual_start_date));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitForSelectedDates(days('2026-10-01', 3));
    fireEvent.change(screen.getByLabelText('實際開始日'), { target: { value: '2026-09-28' } });
    await screen.findByText(/精算結果超出目前允許/); expect(mocks.applyStart).not.toHaveBeenCalled();
  });

  it('需正式重排時呈現 owner 候選日期，人工選日不一致則零寫入拒絕', async () => {
    mocks.previewStart.mockResolvedValue({ ...startCandidate('2026-09-28'), operation: 'reschedule',
      scheduling_version: 0, actual_start: { case_no: CASE, new_actual_start_date: '2026-09-28', official_service_dates: ['2026-09-28', '2026-09-30', '2026-10-02'] } });
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28');
    expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2026-10-02');
    fireEvent.click(screen.getByRole('button', { name: '下一個月' }));
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-02' }));
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-03' }));
    fireEvent.click(screen.getByRole('button', { name: '儲存服務日期' }));
    await screen.findByText(/目前選日與正式重排結果不同/); expect(mocks.applyStart).not.toHaveBeenCalled();
  });

  it('採用正式重排日期時沿用重排 writer，接續確認使用回讀後的新排班版本', async () => {
    let schedulingVersion = 4;
    const requestedDate = '2026-09-27';
    const dates = ['2026-09-28', '2026-09-30', '2026-10-02'];
    mocks.getDates.mockImplementation(async () => ({ ...datesQuery(), scheduling_version: schedulingVersion }));
    mocks.getStart.mockImplementation(async () => ({ ...startQuery(), scheduling_version: schedulingVersion, has_formal_assignments: true }));
    mocks.previewStart.mockResolvedValue({ ...startCandidate(dates[0]), operation: 'reschedule',
      scheduling_version: schedulingVersion, actual_start: { case_no: CASE, new_actual_start_date: requestedDate, official_service_dates: dates } });
    mocks.applyStart.mockImplementation(async (_case, payload) => {
      expect(payload).toEqual(expect.objectContaining({ operation: 'reschedule', new_actual_start_date: requestedDate, expected_order_version: 1, expected_scheduling_version: 4 }));
      actual = dates[0]; orderVersion++; schedulingVersion++;
      return { operation: 'reschedule', case_no: CASE, order_version: orderVersion, scheduling_version: schedulingVersion, preview_fingerprint: fp };
    });
    const normalPreview = mocks.previewDates.getMockImplementation()!;
    const normalApply = mocks.applyDates.getMockImplementation()!;
    mocks.previewDates.mockImplementation(async (...args) => ({ ...await normalPreview(...args), scheduling_version: schedulingVersion }));
    mocks.applyDates.mockImplementation(async (...args) => ({ ...await normalApply(...args), scheduling_version: schedulingVersion }));
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input(requestedDate, dates[0]);
    expect(screen.getByText(`實際開始日將儲存為 ${dates[0]}。`)).toBeInTheDocument();
    await confirm();
    await screen.findByText('服務日期已確認。');
    expect(screen.getByLabelText('實際開始日')).toHaveValue(dates[0]);
    expect(mocks.applyStart).toHaveBeenCalledTimes(1);
    expect(mocks.applyDates).toHaveBeenCalledWith(CASE, expect.objectContaining({
      expected_order_version: 2, expected_scheduling_version: 5, service_dates: dates,
    }), expect.anything());
  });

  it.each(['休周六', '休周日', '週休2日', '連續服務'])('沿用 server 的 %s 計算契約', async (mode) => {
    serviceMode = mode; render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28');
    expect(mocks.calculate).toHaveBeenCalledWith({ case_no: CASE, actual_start_date: '2026-09-28', target_service_days: 3, service_mode: mode, custom_holiday_rest_dates: [] }, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(within(screen.getByLabelText('此次選定服務日期摘要')).getByText('3 / 3 天')).toBeInTheDocument();
  });

  it('第一步已保存時標示下游尚不可接續，服務日期正式回讀後自動解除', async () => {
    mocks.previewDates.mockRejectedValueOnce(new Error('暫時無法核對'));
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28'); await confirm();
    await screen.findByText(/實際開始日已保存，服務日期尚未完成/);
    expect(serviceDatesNeedCompletion(CASE)).toBe(true);
    await confirm(); await screen.findByText('服務日期已確認。');
    expect(serviceDatesNeedCompletion(CASE)).toBe(false);
    expect(screen.getByLabelText('實際開始日')).toHaveValue('2026-09-28');
    expect(orderMutationFlowStore.getServiceDatesDraft(CASE)?.queryView).toMatchObject({
      case_no: CASE, order_version: orderVersion, current_version: confirmedVersion,
      current_dates: days('2026-09-28', 3),
    });
    expect(orderMutationFlowStore.getServiceDatesDraft(CASE)?.receiptView).toMatchObject({
      case_no: CASE, order_version: orderVersion, confirmed_version: confirmedVersion,
      service_dates: days('2026-09-28', 3),
    });
    expect(mocks.applyStart).toHaveBeenCalledOnce();
    expect(mocks.applyDates).toHaveBeenCalledOnce();
  });

  it('未滿約定天數仍可按儲存，警告並定位日期且不送出', async () => {
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28');
    expect(screen.getByRole('button', { name: '儲存服務日期' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-09-30' }));
    window.alert = vi.fn();
    const save = screen.getByRole('button', { name: '儲存服務日期' });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(window.alert).toHaveBeenCalledWith('請選滿 3 天服務日期後再儲存。');
    expect(screen.getByLabelText('服務日期選擇')).toHaveFocus();
    expect(screen.getByRole('alert')).toHaveTextContent('請選滿 3 天');
    expect(screen.queryByLabelText('服務日期確認內容')).not.toBeInTheDocument();
    expect(mocks.applyStart).not.toHaveBeenCalled();
  });

  it('直接儲存會先檢查再保存，同一次操作處理中不能重複提交', async () => {
    actual = '2026-10-01'; confirmedVersion = 1; confirmedDates = days(actual, 3);
    let resolve!: (value: object) => void;
    mocks.previewDates.mockImplementationOnce(() => new Promise(done => { resolve = done; }));
    render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitForSelectedDates(confirmedDates);
    expect(screen.queryByRole('button', { name: '預覽服務日期' })).not.toBeInTheDocument();
    const save = screen.getByRole('button', { name: '儲存服務日期' });
    fireEvent.click(save); fireEvent.click(save);
    await waitFor(() => expect(mocks.previewDates).toHaveBeenCalledOnce());
    expect(mocks.applyDates).not.toHaveBeenCalled();
    expect(screen.getByLabelText('實際開始日')).toBeDisabled();
    await act(async () => resolve({ case_no: CASE, order_version: orderVersion, scheduling_version: 0, current_version: confirmedVersion, service_dates: confirmedDates, weeks: [], preview_fingerprint: fp }));
    await screen.findByText('服務日期已確認。');
    expect(mocks.applyDates).toHaveBeenCalledOnce();
  });

  it('上方開始日按鈕只保存開始日，服務日期正式回讀後才前往確認排班', async () => {
    const onOpenArrangement = vi.fn(() => expect(orderMutationFlowStore.getServiceDatesDraft(CASE)?.status).toBe('observed'));
    render(<OrderServiceDatesPanel caseNo={CASE} onOpenArrangement={onOpenArrangement} />);
    await input('2026-09-28');
    fireEvent.click(screen.getByRole('button', { name: '儲存實際開始日' }));
    await screen.findByText('實際開始日已儲存；服務日期尚未儲存。');
    expect(actual).toBe('2026-09-28');
    expect(mocks.applyStart).toHaveBeenCalledOnce();
    expect(mocks.applyDates).not.toHaveBeenCalled();
    expect(serviceDatesNeedCompletion(CASE)).toBe(true);
    expect(onOpenArrangement).not.toHaveBeenCalled();
    await confirm();
    await screen.findByText('服務日期已確認。');
    expect(mocks.applyStart).toHaveBeenCalledOnce();
    expect(mocks.applyDates).toHaveBeenCalledOnce();
    expect(onOpenArrangement).toHaveBeenCalledOnce();
    expect(serviceDatesNeedCompletion(CASE)).toBe(false);
  });

  it('開始日單獨保存結果不明時，接續原操作只核對開始日，不擅自保存日期表', async () => {
    const onOpenArrangement = vi.fn();
    const originalApply = mocks.applyStart.getMockImplementation()!;
    mocks.applyStart.mockImplementationOnce(async (...args) => { await originalApply(...args); throw new Error('network outcome unknown'); });
    render(<OrderServiceDatesPanel caseNo={CASE} onOpenArrangement={onOpenArrangement} />);
    await input('2026-09-28');
    fireEvent.click(screen.getByRole('button', { name: '儲存實際開始日' }));
    fireEvent.click(await screen.findByRole('button', { name: '讀取開始日結果並接續保存' }));
    await screen.findByText('實際開始日已儲存；服務日期尚未儲存。');
    expect(mocks.applyStart).toHaveBeenCalledOnce();
    expect(mocks.applyDates).not.toHaveBeenCalled();
    expect(onOpenArrangement).not.toHaveBeenCalled();
  });

  it('保存成功後再次人工選日，可用新的核對操作保存而不重送開始日', async () => {
    render(<OrderServiceDatesPanel caseNo={CASE} />); await input('2026-09-28'); await confirm();
    await screen.findByText('服務日期已確認。');
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-09-30' }));
    fireEvent.click(screen.getByRole('button', { name: '下一個月' }));
    fireEvent.click(screen.getByRole('button', { name: '服務日期 2026-10-02' }));
    await confirm(); await screen.findByText('服務日期已確認。');
    expect(mocks.applyStart).toHaveBeenCalledTimes(1);
    expect(confirmedDates).toEqual(['2026-09-28', '2026-09-29', '2026-10-02']);
  });

  it('案件切換後較晚返回的試算不能寫入新案件的草稿', async () => {
    let resolve!: (value: ReturnType<typeof result>) => void;
    mocks.calculate.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    const view = render(<OrderServiceDatesPanel caseNo={CASE} />);
    await waitFor(() => expect(screen.getByLabelText('實際開始日')).toHaveValue('2026-10-01'));
    fireEvent.change(screen.getByLabelText('實際開始日'), { target: { value: '2026-09-28' } });
    await waitFor(() => expect(mocks.calculate).toHaveBeenCalledTimes(1));
    const otherDates = days('2026-11-01', 3);
    mocks.getDates.mockResolvedValue({ ...datesQuery(), case_no: 'OTHER', current_version: 1,
      current_dates: otherDates, selectable_dates: days('2026-11-01', 33) });
    mocks.getStart.mockResolvedValue({ ...startQuery(), case_no: 'OTHER', planned_start_date: '2026-11-01',
      current_actual_start_date: '2026-11-01' });
    mocks.getCalendar.mockResolvedValue({ case_no: 'OTHER', service_mode: '連續服務' });
    view.rerender(<OrderServiceDatesPanel caseNo="OTHER" />);
    await waitFor(() => expect(screen.getByLabelText('實際開始日')).toHaveValue('2026-11-01'));
    await waitForSelectedDates(otherDates);
    await act(async () => resolve(result('2026-09-28')));
    expectCalendarSelection(otherDates);
    expect(orderMutationFlowStore.getServiceDatesDraft('OTHER')?.selectedDates).toEqual(otherDates);
    expect(orderMutationFlowStore.getServiceDatesDraft('OTHER')?.queryView?.case_no).toBe('OTHER');
    expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
  });

  it('外層投影刷新只更新已保存日期，不重新計算或清空同基準草稿', async () => {
    actual = '2026-10-01'; confirmedVersion = 1; confirmedDates = ['2026-10-01', '2026-10-03', '2026-10-05'];
    const view = render(<OrderServiceDatesPanel caseNo={CASE} projectionRevision={0} />);
    await waitForSelectedDates(confirmedDates);
    confirmedVersion = 2; confirmedDates = ['2026-10-01', '2026-10-04', '2026-10-06'];
    view.rerender(<OrderServiceDatesPanel caseNo={CASE} projectionRevision={1} />);
    await waitForSelectedDates(confirmedDates);
    expectCalendarSelection(confirmedDates);
    expect(mocks.calculate).not.toHaveBeenCalled();
  });

  it('已有生效班表時顯示 owner 現行日期，只經開始日更正入口調整，不編輯舊確認表', async () => {
    actual = '2026-10-02'; confirmedVersion = 1; confirmedDates = days('2026-10-01', 3);
    const currentDates = days('2026-10-02', 3);
    const onOpenActualStart = vi.fn();
    render(<OrderServiceDatesPanel caseNo={CASE} onOpenActualStart={onOpenActualStart} currentAssignmentPlan={{
      case_no: CASE, order_version: 1, scheduling_version: 0, scheduling_generation: 1, client_finance_version: 1,
      payroll_version: 1, contracted_service_days: 3, service_hours_per_day: 8, service_started: false,
      assignments: [{ assignment_id: 1, candidate_key: null, staff_id: 1, sequence: 1, assigned_start_date: currentDates[0], assigned_end_date: currentDates[2], official_service_dates: currentDates, actual_hours: null, lineage_source_assignment_ids: [] }],
    }} />);
    await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('2026-10-04'));
    expect(screen.queryByLabelText('實際開始日')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '儲存服務日期' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '服務日期 2026-10-04' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: '服務日期 2026-10-04' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '更正實際開始日' }));
    expect(onOpenActualStart).toHaveBeenCalledOnce();
    expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
  });
});
