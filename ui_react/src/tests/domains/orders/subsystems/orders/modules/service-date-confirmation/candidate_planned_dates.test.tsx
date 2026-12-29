import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { CandidatePlannedServiceDates, inferRestWeekdays } from '../../../../../../../components/CandidatePlannedServiceDates';
import { OrderCandidateContactStatusPanel } from '../../../../../../../components/OrderCandidateContactStatusPanel';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';
import { ApiNetworkError } from '../../../../../../../api/shared/typed_errors';

const mocks = vi.hoisted(() => ({ terms: vi.fn(), mode: vi.fn(), query: vi.fn(), preview: vi.fn(), apply: vi.fn(), calculate: vi.fn(), weekly: vi.fn() }));
vi.mock('../../../../../../../api/orders/order_query_client', () => ({ ordersQueryClient: { getOrderTerms: mocks.terms, getOrderCalendarDetail: mocks.mode } }));
vi.mock('../../../../../../../api/orders/order_mutation_client', () => ({ ordersMutationClient: { getServiceDates: mocks.query, previewServiceDates: mocks.preview, applyServiceDates: mocks.apply } }));
vi.mock('../../../../../../../api/scheduling/schedule_precision_client', () => ({ schedulePrecisionClient: { calculate: mocks.calculate } }));
vi.mock('../../../../../../../api/scheduling/candidate_contact_pool_client', () => ({
  createCandidateInformationSendCommand: vi.fn(), createCandidateWillingnessCommand: vi.fn(),
  candidateContactPoolClient: {
    previewWeeklyService: mocks.weekly,
    previewCaseWeeklyService: (caseNo: string, options: unknown) => mocks.weekly(caseNo, undefined, options),
    query: vi.fn(async (caseNo: string) => ({ case_no: caseNo, pool_id: null, candidates: [] })),
    previewCaseInformation: vi.fn(async (caseNo: string, kind: number) => ({
      case_no: caseNo, info_type: kind, start_date: '2026-11-05', line_sections: [], send_allowed: true,
    })),
  },
}));
const CASE = 'PLANNED-UI';
const fingerprint = 'a'.repeat(64);
const chosen = ['2026-11-05', '2026-11-07', '2026-11-09'];
const range = Array.from({ length: 51 }, (_, i) => new Date(Date.UTC(2026, 10, 5 + i)).toISOString().slice(0, 10));
let saved: string[], version: number | null, orderVersion: number, schedulingGeneration: number;
const query = () => ({ case_no: CASE, order_version: orderVersion, scheduling_version: schedulingGeneration, contracted_service_days: 3,
  suggested_dates: [], selectable_dates: range, current_version: version, current_dates: saved, bound_staff: [], arrangement_pending: false });
const result = (dates = chosen) => ({ actual_start_date: '2026-11-05', target_service_days: 3,
  national_holidays_found: [], day_by_day: dates.map(date => ({ date, is_work_day: true })) });
const onPreview = vi.fn();
const onSaved = vi.fn();
const open = () => render(<CandidatePlannedServiceDates caseNo={CASE} candidateId={7} startDate="2026-11-05" onPreview={onPreview} onSaved={onSaved} />);
async function choose() {
  await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期五' })).toBeEnabled());
  fireEvent.click(screen.getByRole('checkbox', { name: '星期五' }));
  fireEvent.click(screen.getByRole('checkbox', { name: '星期日' }));
  await waitFor(() => expect(screen.getByRole('button', { name: '保存預計日期' })).toBeEnabled());
}
beforeEach(() => {
  Object.values(mocks).forEach(mock => mock.mockReset()); onPreview.mockReset(); onSaved.mockReset();
  saved = []; version = null; orderVersion = 1; schedulingGeneration = 0; orderMutationFlowStore.clearAll();
  mocks.terms.mockImplementation(async () => ({ case_no: CASE, order_version: orderVersion, scheduling_version: schedulingGeneration, scheduling_generation: schedulingGeneration, assignments: [], terms: {} }));
  mocks.mode.mockResolvedValue({ case_no: CASE, service_mode: null, original_service_type: '休五、日' });
  mocks.query.mockImplementation(async () => query());
  mocks.calculate.mockImplementation(async () => result());
  mocks.weekly.mockImplementation(async (_case, _candidate, options) => ({ case_no: CASE, candidate_id: 7,
    date_basis: options?.serviceDates ? 'draft' : version ? 'confirmed' : 'planned', rows: [], warnings: [] }));
  mocks.preview.mockImplementation(async (_case, { service_dates }) => ({ case_no: CASE, order_version: orderVersion, scheduling_version: schedulingGeneration,
    current_version: version, service_dates, weeks: [], preview_fingerprint: fingerprint }));
  mocks.apply.mockImplementation(async (_case, payload) => {
    saved = payload.service_dates; version = (version ?? 0) + 1;
    return { case_no: CASE, confirmed_version: version, order_version: orderVersion, scheduling_version: schedulingGeneration, service_dates: saved, preview_fingerprint: fingerprint };
  });
});

it.each([0, 1])('無正式指派（generation=%i）即時試算零寫入，一次保存日期，無第二步確認；重開使用保存日期，短區間不推算星期', async generation => {
  schedulingGeneration = generation;
  const view = open(); await choose();
  expect(screen.queryByText(/目前已有正式安排，這裡的預計日期不能修改/)).not.toBeInTheDocument();
  expect(screen.queryByText(/尚未讀到完整的正式班表日期/)).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: '無固定週休' })).toBeEnabled();
  expect(onSaved).not.toHaveBeenCalled();
  expect(screen.getByLabelText('原始匯入服務方式')).toHaveTextContent('休五、日');
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ service_mode: '休五、日', custom_rest_weekdays: [4, 6] }));
  expect(mocks.weekly).toHaveBeenLastCalledWith(CASE, 7, { serviceDates: chosen });
  expect(mocks.apply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '保存預計日期' }));
  await waitFor(() => expect(onPreview).toHaveBeenLastCalledWith(expect.objectContaining({ date_basis: 'confirmed' })));
  expect(mocks.apply).toHaveBeenCalledTimes(1);
  expect(onSaved).toHaveBeenCalledTimes(1);
  expect(mocks.apply.mock.calls[0][1].service_dates).toEqual(chosen);
  expect(mocks.apply.mock.calls[0][1].expected_scheduling_version).toBe(generation);
  expect(saved).toEqual(chosen);
  expect(mocks.apply.mock.calls[0][1]).not.toHaveProperty('custom_rest_weekdays');
  expect(screen.queryByRole('button', { name: /確認/ })).not.toBeInTheDocument();
  view.unmount(); const count = mocks.calculate.mock.calls.length;
  open(); await screen.findByRole('checkbox', { name: '星期五' }); expect(screen.queryByText(/預計服務日期：/)).not.toBeInTheDocument();
  expect(screen.getByRole('checkbox', { name: '星期五' })).not.toBeChecked();
  await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期五' })).toBeEnabled());
  expect(mocks.calculate).toHaveBeenCalledTimes(count + 1);
  expect(onSaved).toHaveBeenCalledTimes(1);
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
});

const januaryRange = Array.from({ length: 13 }, (_, i) => new Date(Date.UTC(2027, 0, 14 + i)).toISOString().slice(0, 10));
const weekdayServiceDates = januaryRange.filter(value => {
  const weekday = new Date(`${value}T00:00:00Z`).getUTCDay();
  return weekday !== 0 && weekday !== 6;
});

it('依 UTC 星期推算整週跨度的固定休假，日期順序與重複日期不影響', () => {
  expect(inferRestWeekdays(weekdayServiceDates)).toEqual([5, 6]);
  expect(inferRestWeekdays([...weekdayServiceDates].reverse().concat(weekdayServiceDates[0]))).toEqual([5, 6]);
});

it('七天以上皆服務時推算無固定週休', () => {
  expect(inferRestWeekdays(januaryRange)).toEqual([]);
  expect(inferRestWeekdays(januaryRange.slice(0, 7))).toEqual([]);
});

it('不足一整週或未保存日期不自動推算，日期無效亦不推算', () => {
  expect(inferRestWeekdays(januaryRange.slice(0, 6))).toBeNull();
  expect(inferRestWeekdays([])).toBeNull();
  expect(inferRestWeekdays(['2027-01-14', '2027-02-30'])).toBeNull();
});

it('已保存的固定週休重新開啟時還原勾選與狀態、不重算也不標記異動', async () => {
  saved = weekdayServiceDates;
  version = 1;
  mocks.query.mockImplementation(async () => ({
    ...query(), contracted_service_days: weekdayServiceDates.length, selectable_dates: januaryRange,
  }));
  const onEditStateChange = vi.fn();
  render(<CandidatePlannedServiceDates caseNo={CASE} candidateId={7} startDate="2027-01-14"
    onPreview={onPreview} onSaved={onSaved} onEditStateChange={onEditStateChange} />);
  await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期六' })).toBeEnabled());
  const checkboxes = within(screen.getByRole('group', { name: '人工選定休假星期' })).getAllByRole('checkbox');
  expect(checkboxes.map(checkbox => (checkbox as HTMLInputElement).checked)).toEqual([false, false, false, false, false, true, true]);
  expect(screen.getByText(`已保存預計日期：共 ${weekdayServiceDates.length} 天`)).toBeVisible();
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
  expect(screen.queryByRole('group', { name: '國定假日出勤設定' })).not.toBeInTheDocument();
  expect(mocks.calculate).toHaveBeenCalledTimes(1);
  expect(mocks.calculate).toHaveBeenCalledWith(expect.objectContaining({ actual_start_date: '2027-01-14', target_service_days: 13, custom_rest_weekdays: [], custom_holiday_rest_dates: [] }), expect.objectContaining({ signal: expect.any(AbortSignal) }));
  expect(mocks.preview).not.toHaveBeenCalled();
  expect(mocks.apply).not.toHaveBeenCalled();
  expect(mocks.weekly).toHaveBeenCalledTimes(1);
  expect(onEditStateChange).toHaveBeenLastCalledWith({ dirty: false, busy: false });
  expect(onEditStateChange.mock.calls.some(([state]) => state.dirty)).toBe(false);
});

it('保存回讀以已保存日期推算週休，而不是留下本輪暫存勾選', async () => {
  mocks.query.mockImplementation(async () => ({
    ...query(), contracted_service_days: weekdayServiceDates.length, selectable_dates: januaryRange,
  }));
  mocks.calculate.mockImplementation(async () => ({
    actual_start_date: '2027-01-14', target_service_days: weekdayServiceDates.length,
    national_holidays_found: [], day_by_day: weekdayServiceDates.map(date => ({ date, is_work_day: true })),
  }));
  render(<CandidatePlannedServiceDates caseNo={CASE} candidateId={7} startDate="2027-01-14" onPreview={onPreview} onSaved={onSaved} />);
  await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期日' })).toBeEnabled());
  fireEvent.click(screen.getByRole('checkbox', { name: '星期日' }));
  await waitFor(() => expect(screen.getByRole('button', { name: '保存預計日期' })).toBeEnabled());
  expect(screen.getByRole('checkbox', { name: '星期六' })).not.toBeChecked();
  expect(screen.queryByText(/已保存預計日期/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '保存預計日期' }));
  await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  expect(screen.getByRole('checkbox', { name: '星期六' })).toBeChecked();
  expect(screen.getByRole('checkbox', { name: '星期日' })).toBeChecked();
  expect(screen.getByText(`已保存預計日期：共 ${weekdayServiceDates.length} 天`)).toBeVisible();
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
  expect(saved).toEqual(weekdayServiceDates);
  expect(mocks.calculate).toHaveBeenCalledTimes(1);
  expect(mocks.apply).toHaveBeenCalledTimes(1);
});

it('較晚回來的舊試算不覆蓋新日期與預覽', async () => {
  let finish!: (value: ReturnType<typeof result>) => void;
  mocks.calculate.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  open(); await choose();
  await act(async () => finish(result(['2026-11-05', '2026-11-06', '2026-11-07'])));
  expect(mocks.weekly).toHaveBeenLastCalledWith(CASE, 7, { serviceDates: chosen });
  fireEvent.click(screen.getByRole('button', { name: '保存預計日期' }));
  await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  expect(saved).toEqual(chosen);
});

it('全部休假停止計算與保存', async () => {
  open(); await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期一' })).toBeEnabled());
  for (const label of ['星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日']) fireEvent.click(screen.getByRole('checkbox', { name: label }));
  await screen.findByText('請至少保留一天可服務的星期。');
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
  expect(mocks.calculate.mock.calls.every(([request]) => request.custom_rest_weekdays.length < 7)).toBe(true);
  expect(mocks.apply).not.toHaveBeenCalled();
});

it('保存前有他人更新版本時不覆寫', async () => {
  open(); await choose(); orderVersion = 2;
  fireEvent.click(screen.getByRole('button', { name: '保存預計日期' }));
  await screen.findByText('案件日期已被更新，請重新開啟後再保存。');
  expect(mocks.apply).not.toHaveBeenCalled();
  expect(onSaved).not.toHaveBeenCalled();
});

it('保存結果未明時沿用原冪等鍵，不能重新試算覆蓋原操作', async () => {
  mocks.apply.mockRejectedValueOnce(new ApiNetworkError('連線中斷'));
  open(); await choose(); fireEvent.click(screen.getByRole('button', { name: '保存預計日期' }));
  await screen.findByRole('button', { name: '接續保存預計日期' });
  expect(onSaved).not.toHaveBeenCalled();
  expect(screen.getByRole('checkbox', { name: '星期五' })).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: '接續保存預計日期' }));
  await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  expect(mocks.apply.mock.calls[0][2].idempotencyKey).toBe(mocks.apply.mock.calls[1][2].idempotencyKey);
});

it('詢問面板先顯示每週服務說明，保存完成回讀後通知工作台刷新', async () => {
  const onObserved = vi.fn();
  render(<OrderCandidateContactStatusPanel caseNo={CASE} presentation="workbench" onObserved={onObserved} />);
  expect(screen.getByRole('heading', { name: '1. 設定每週服務說明' })).toBeInTheDocument();
  expect(await screen.findByText('如果是連續服務，請直接點擊「無固定週休」。')).toBeVisible();
  await choose();
  fireEvent.click(screen.getByRole('button', { name: '收起每週服務說明設定' }));
  expect(screen.queryByRole('button', { name: '保存預計日期' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '展開每週服務說明設定' }));
  expect(screen.getByRole('checkbox', { name: '星期五' })).toBeChecked();
  expect(onObserved).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '保存預計日期' }));
  await waitFor(() => expect(onObserved).toHaveBeenCalledTimes(1));
  expect(saved).toEqual(chosen);
  expect(mocks.apply).toHaveBeenCalledTimes(1);
});


it.each([0, 1])('無正式指派（generation=%i）國定假日預設上班，可逐日切換休假；固定週休日優先且保存後重開讀回服務日', async generation => {
  schedulingGeneration = generation;
  const holiday = '2026-11-06';
  const holidayWorkDates = ['2026-11-05', holiday, '2026-11-07'];
  mocks.calculate.mockImplementation(async request => {
    const worked = !request.custom_holiday_rest_dates.includes(holiday)
      && !request.custom_rest_weekdays.includes(4);
    return { ...result(worked ? holidayWorkDates : chosen),
      national_holidays_found: [{ date: holiday, name: '測試國定假日', is_worked: worked }] };
  });
  const view = open();
  await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期日' })).toBeEnabled());
  fireEvent.click(screen.getByRole('checkbox', { name: '星期日' }));
  const group = await screen.findByRole('radiogroup', { name: '2026-11-06 測試國定假日出勤' });
  const workRadio = within(group).getByRole('radio', { name: '上班' });
  const restRadio = within(group).getByRole('radio', { name: '休假' });
  expect(workRadio).toBeChecked();
  expect(workRadio).toBeEnabled();
  expect(restRadio).not.toBeChecked();
  expect(restRadio).toBeEnabled();
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_holiday_rest_dates: [] }));
  expect(mocks.weekly).toHaveBeenLastCalledWith(CASE, 7, { serviceDates: holidayWorkDates });
  fireEvent.click(restRadio);
  await waitFor(() => expect(mocks.weekly).toHaveBeenLastCalledWith(CASE, 7, { serviceDates: chosen }));
  expect(restRadio).toBeChecked();
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_holiday_rest_dates: [holiday] }));
  fireEvent.click(workRadio);
  await waitFor(() => expect(mocks.weekly).toHaveBeenLastCalledWith(CASE, 7, { serviceDates: holidayWorkDates }));
  fireEvent.click(screen.getByRole('checkbox', { name: '星期五' }));
  await screen.findByText(/依固定週休仍放假/);
  expect(workRadio).toBeChecked();
  expect(mocks.weekly).toHaveBeenLastCalledWith(CASE, 7, { serviceDates: chosen });
  fireEvent.click(screen.getByRole('checkbox', { name: '星期五' }));
  await waitFor(() => expect(mocks.weekly).toHaveBeenLastCalledWith(CASE, 7, { serviceDates: holidayWorkDates }));
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_holiday_rest_dates: [] }));
  await waitFor(() => expect(screen.getByRole('button', { name: '保存預計日期' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: '保存預計日期' }));
  await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  expect(mocks.apply.mock.calls[0][1].service_dates).toEqual(holidayWorkDates);
  expect(mocks.apply.mock.calls[0][1]).not.toHaveProperty('custom_holiday_rest_dates');
  view.unmount();
  open();
  await waitFor(() => expect(onPreview).toHaveBeenLastCalledWith(expect.objectContaining({ date_basis: 'confirmed' })));
  expect(saved).toEqual(holidayWorkDates);
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
});

it('同區間兩個國定假日可各自選上班或休假', async () => {
  const holiday1 = '2026-11-06', holiday2 = '2026-11-07';
  mocks.calculate.mockImplementation(async request => ({
    ...result(['2026-11-05', holiday1, holiday2, '2026-11-09', '2026-11-10']
      .filter(date => !request.custom_holiday_rest_dates.includes(date)).slice(0, 3)),
    national_holidays_found: [holiday1, holiday2].map(date => ({
      date, name: '測試國定假日', is_worked: !request.custom_holiday_rest_dates.includes(date),
    })),
  }));
  open();
  await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期日' })).toBeEnabled());
  fireEvent.click(screen.getByRole('checkbox', { name: '星期日' }));
  const first = within(await screen.findByRole('radiogroup', { name: `${holiday1} 測試國定假日出勤` }));
  const second = within(screen.getByRole('radiogroup', { name: `${holiday2} 測試國定假日出勤` }));
  await act(async () => { fireEvent.click(first.getByRole('radio', { name: '休假' })); });
  expect(first.getByRole('radio', { name: '休假' })).toBeChecked();
  expect(second.getByRole('radio', { name: '上班' })).toBeChecked();
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_holiday_rest_dates: [holiday1] }));
  await act(async () => { fireEvent.click(second.getByRole('radio', { name: '休假' })); });
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_holiday_rest_dates: [holiday1, holiday2] }));
  await act(async () => { fireEvent.click(first.getByRole('radio', { name: '上班' })); });
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_holiday_rest_dates: [holiday2] }));
});

const juneRange = Array.from({ length: 12 }, (_, i) => new Date(Date.UTC(2027, 5, 1 + i)).toISOString().slice(0, 10));
const savedHoliday = '2027-06-09';
const juneSaved = juneRange.filter(date => new Date(`${date}T00:00:00Z`).getUTCDay() !== 0 && date !== savedHoliday);
const juneHoliday = { date: savedHoliday, name: '端午節', is_worked: true };
function setupJune() {
  saved = juneSaved;
  version = 1;
  mocks.query.mockImplementation(async () => ({ ...query(), contracted_service_days: juneSaved.length, selectable_dates: juneRange }));
  mocks.calculate.mockImplementation(async request => ({
    ...result(juneSaved),
    actual_start_date: '2027-06-01', target_service_days: request.target_service_days,
    national_holidays_found: [juneHoliday],
  }));
}
function openJune(onEditStateChange = vi.fn()) {
  return render(<CandidatePlannedServiceDates caseNo={CASE} candidateId={7} startDate="2027-06-01"
    onPreview={onPreview} onSaved={onSaved} onEditStateChange={onEditStateChange} />);
}

it('已保存的國定假日初載即回顯，依保存日期休假且切換週休不洗回上班', async () => {
  setupJune();
  const onEditStateChange = vi.fn();
  openJune(onEditStateChange);
  const group = within(await screen.findByRole('radiogroup', { name: '2027-06-09 端午節出勤' }));
  await waitFor(() => expect(group.getByRole('radio', { name: '休假' })).toBeEnabled());
  expect(group.getByRole('radio', { name: '休假' })).toBeChecked();
  expect(screen.getByRole('checkbox', { name: '星期日' })).toBeChecked();
  expect(screen.getByText(`已保存預計日期：共 ${juneSaved.length} 天`)).toBeVisible();
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
  expect(onEditStateChange.mock.calls.some(([state]) => state.dirty)).toBe(false);
  expect(mocks.calculate).toHaveBeenCalledTimes(1);
  // Calendar-span lookup, not a shorter workday-based schedule that can miss the final holidays.
  expect(mocks.calculate).toHaveBeenCalledWith(expect.objectContaining({
    actual_start_date: '2027-06-01', target_service_days: juneRange.length,
    custom_rest_weekdays: [], custom_holiday_rest_dates: [],
  }), expect.objectContaining({ signal: expect.any(AbortSignal) }));
  expect(mocks.apply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('checkbox', { name: '星期六' }));
  await waitFor(() => expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({
    target_service_days: juneSaved.length, custom_rest_weekdays: [5, 6], custom_holiday_rest_dates: [savedHoliday],
  })));
  expect(group.getByRole('radio', { name: '休假' })).toBeChecked();
});

it('已保存日期的國假清單讀取失敗不可洗掉休日，重試後才開放編輯', async () => {
  setupJune();
  mocks.calculate.mockRejectedValueOnce(new Error('假日讀取失敗'));
  openJune();
  expect(await screen.findByRole('alert')).toHaveTextContent('假日讀取失敗');
  expect(screen.getByRole('checkbox', { name: '星期六' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
  expect(screen.getByText(`已保存預計日期：共 ${juneSaved.length} 天`)).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: '重新讀取國定假日' }));
  const group = within(await screen.findByRole('radiogroup', { name: '2027-06-09 端午節出勤' }));
  expect(group.getByRole('radio', { name: '休假' })).toBeChecked();
  expect(screen.getByRole('checkbox', { name: '星期六' })).toBeEnabled();
  expect(mocks.apply).not.toHaveBeenCalled();
});

it('切換範圍或卸載時中止初始國假讀取，不回填已離開案件', async () => {
  setupJune();
  let finish!: (value: unknown) => void;
  mocks.calculate.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  const view = openJune();
  await waitFor(() => expect(mocks.calculate).toHaveBeenCalledTimes(1));
  const signal = mocks.calculate.mock.calls[0][1].signal;
  view.unmount();
  expect(signal.aborted).toBe(true);
  await act(async () => finish({ ...result(juneSaved), national_holidays_found: [juneHoliday] }));
  expect(mocks.apply).not.toHaveBeenCalled();
});

it('已有正式指派不試算或開放修改國假', async () => {
  setupJune();
  mocks.terms.mockResolvedValue({ case_no: CASE, order_version: orderVersion, scheduling_version: schedulingGeneration,
    assignments: [{ service_dates: juneSaved }], terms: {} });
  openJune();
  expect(await screen.findByText(/目前已有正式安排/)).toBeVisible();
  expect(screen.getByRole('checkbox', { name: '星期六' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
  expect(mocks.calculate).not.toHaveBeenCalled();
});

it('不足一週仍回顯已保存國假，但不猜固定週休；先保留原休假再選週休', async () => {
  saved = chosen;
  version = 1;
  const holiday = '2026-11-06';
  mocks.calculate.mockImplementation(async request => ({
    ...result(), target_service_days: request.target_service_days,
    national_holidays_found: [{ date: holiday, name: '測試國定假日', is_worked: true }],
  }));
  open();
  const group = within(await screen.findByRole('radiogroup', { name: '2026-11-06 測試國定假日出勤' }));
  expect(group.getByRole('radio', { name: '休假' })).toBeChecked();
  expect(group.getByRole('radio', { name: '休假' })).toBeDisabled();
  expect(screen.getByText(/固定週休未能推算/)).toBeVisible();
  expect(screen.getByRole('checkbox', { name: '星期五' })).not.toBeChecked();
  expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
  await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期日' })).toBeEnabled());
  fireEvent.click(screen.getByRole('checkbox', { name: '星期日' }));
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_rest_weekdays: [6], custom_holiday_rest_dates: [holiday] }));
  expect(group.getByRole('radio', { name: '休假' })).toBeChecked();
});

it('已確認服務日之前的約定開始日若為國假，一併查詢；固定週休國假不重複推成個別休假', async () => {
  setupJune();
  saved = juneSaved.slice(1);
  mocks.query.mockImplementation(async () => ({ ...query(), contracted_service_days: saved.length, selectable_dates: juneRange }));
  mocks.terms.mockResolvedValue({ case_no: CASE, order_version: orderVersion, scheduling_version: schedulingGeneration,
    assignments: [], terms: { planned_start_date: '2027-06-01' } });
  mocks.calculate.mockImplementation(async request => ({
    ...result(saved), target_service_days: request.target_service_days,
    national_holidays_found: ['2027-06-01', '2027-06-06', '2027-06-13'].map(date => ({ date, name: '測試國定假日', is_worked: true })),
  }));
  render(<CandidatePlannedServiceDates caseNo={CASE} candidateId={7} startDate="2027-06-02" onPreview={onPreview} />);
  const first = within(await screen.findByRole('radiogroup', { name: '2027-06-01 測試國定假日出勤' }));
  const sunday = within(screen.getByRole('radiogroup', { name: '2027-06-06 測試國定假日出勤' }));
  expect(first.getByRole('radio', { name: '休假' })).toBeChecked();
  expect(sunday.getByRole('radio', { name: '上班' })).toBeChecked();
  expect(screen.getByText(/依固定週休仍放假/)).toBeVisible();
  expect(screen.queryByRole('radiogroup', { name: '2027-06-13 測試國定假日出勤' })).not.toBeInTheDocument();
  expect(mocks.calculate).toHaveBeenCalledWith(expect.objectContaining({ actual_start_date: '2027-06-01', target_service_days: 12 }), expect.objectContaining({ signal: expect.any(AbortSignal) }));
  await waitFor(() => expect(screen.getByRole('checkbox', { name: '星期日' })).toBeEnabled());
  fireEvent.click(screen.getByRole('checkbox', { name: '星期日' }));
  expect(mocks.calculate).toHaveBeenLastCalledWith(expect.objectContaining({ custom_rest_weekdays: [], custom_holiday_rest_dates: ['2027-06-01'] }));
});
