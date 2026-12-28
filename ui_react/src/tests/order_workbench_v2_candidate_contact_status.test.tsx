import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrderCandidateContactStatusPanel } from '../components/OrderCandidateContactStatusPanel';
import type { CandidateContactPool } from '../api/scheduling/candidate_contact_pool_client';

const mocks = vi.hoisted(() => ({
  query: vi.fn(),
  previewCaseInformation: vi.fn(),
  previewCaseWeeklyService: vi.fn(),
  getOrderTerms: vi.fn(),
  getOrderCalendarDetail: vi.fn(),
  getServiceDates: vi.fn(),
  previewServiceDates: vi.fn(),
  applyServiceDates: vi.fn(),
  calculate: vi.fn(),
  sendInformation: vi.fn(),
  recordWillingness: vi.fn(),
  addCandidates: vi.fn(),
  createCandidateWillingnessCommand: vi.fn(),
  createCandidateInformationSendCommand: vi.fn(),
}));

vi.mock('../api/scheduling/candidate_contact_pool_client', () => ({
  candidateContactPoolClient: {
    query: mocks.query,
    previewCaseInformation: mocks.previewCaseInformation,
    previewCaseWeeklyService: mocks.previewCaseWeeklyService,
    sendInformation: mocks.sendInformation,
    recordWillingness: mocks.recordWillingness,
    addCandidates: mocks.addCandidates,
  },
  createCandidateInformationSendCommand: mocks.createCandidateInformationSendCommand,
  createCandidateWillingnessCommand: mocks.createCandidateWillingnessCommand,
}));

vi.mock('../api/orders/order_query_client', () => ({
  ordersQueryClient: { getOrderTerms: mocks.getOrderTerms, getOrderCalendarDetail: mocks.getOrderCalendarDetail },
}));
vi.mock('../api/orders/order_mutation_client', async (importOriginal) => {
  const original = await importOriginal<typeof import('../api/orders/order_mutation_client')>();
  return { ...original, ordersMutationClient: { ...original.ordersMutationClient, getServiceDates: mocks.getServiceDates, previewServiceDates: mocks.previewServiceDates, applyServiceDates: mocks.applyServiceDates } };
});

vi.mock('../api/scheduling/schedule_precision_client', async (importOriginal) => {
  const original = await importOriginal<typeof import('../api/scheduling/schedule_precision_client')>();
  return { ...original, schedulePrecisionClient: { calculate: mocks.calculate } };
});

function pool(
  firstWillingness: CandidateContactPool['candidates'][number]['willingness'] = 'willing',
  firstReason: string | null = null,
  latestWillingnessEventId: number | null = null,
): CandidateContactPool {
  return {
    pool_id: 9,
    case_no: 'CASE-CONTACT',
    candidates: [
      {
        id: 17,
        staff_id: 8892,
        service_start_date: '2026-09-01',
        service_end_date: '2026-09-05',
        status: 'active',
        created_at: '2026-09-03T00:00:00Z',
        staff_name: '月嫂甲',
        willingness: firstWillingness,
        reason: firstReason,
        latest_willingness_event_id: latestWillingnessEventId,
        information: {
          '1': { status: 'sent', sent_at: '2026-09-03T00:05:00Z', event_id: 41, line_task_id: 51 },
          '2': { status: 'retryable_failed', sent_at: '2026-09-03T00:06:00Z', event_id: null, line_task_id: null },
        },
      },
      {
        id: 18,
        staff_id: 8893,
        service_start_date: '2026-09-01',
        service_end_date: '2026-09-05',
        status: 'selected',
        created_at: '2026-09-03T00:01:00Z',
        staff_name: '月嫂乙',
        willingness: 'unwilling',
        reason: '日期不合',
        latest_willingness_event_id: null,
        information: { '1': null, '2': null },
      },
    ],
  };
}

describe('待辦看板 Beta 第 3～4 階候選聯絡狀態', () => {
  it('寄送前在指定候選月嫂卡片提示缺少 LINE 綁定', async () => {
    const data = pool();
    data.candidates[0].line_recipient_ready = false;
    data.candidates[1].line_recipient_ready = true;
    mocks.query.mockResolvedValue(data);
    render(<OrderCandidateContactStatusPanel caseNo="CASE-CONTACT" />);
    expect(await screen.findByText(/這位月嫂尚無可用的 LINE 綁定/)).toBeVisible();
    expect(screen.getAllByRole('link', { name: '前往 LINE 身分綁定核對' })).toHaveLength(1);
    expect(screen.getByRole('button', { name: '寄送通知（月嫂甲）' })).toBeDisabled();
    expect(mocks.sendInformation).not.toHaveBeenCalled();
  });

  it('uses canonical union numbers for candidate card labels and ordering', async () => {
    const data = pool();
    data.candidates[0].staff_union_no = 'A10';
    data.candidates[1].staff_union_no = 'A2';
    mocks.query.mockResolvedValue(data);
    render(<OrderCandidateContactStatusPanel caseNo="CASE-CONTACT" />);
    await screen.findByText('A2 月嫂乙');
    expect(Array.from(document.querySelectorAll('.order-candidate-card h4')).map(node => node.textContent))
      .toEqual(['A2 月嫂乙', 'A10 月嫂甲']);
    expect(mocks.recordWillingness).not.toHaveBeenCalled();
  });
  beforeEach(() => {
    Object.values(mocks).forEach((mock) => mock.mockReset());
    mocks.createCandidateWillingnessCommand.mockImplementation((caseNo, candidateId, willingness, reason) => ({
      caseNo,
      candidateId,
      willingness,
      reason,
      actor: 'operator-1',
      eventKey: 'candidate-willingness-test-key',
    }));
    mocks.createCandidateInformationSendCommand.mockImplementation((caseNo, candidateId, previewFingerprint) => ({
      caseNo,
      candidateId,
      previewFingerprint,
      actor: 'operator-1',
      eventKey: 'candidate-information-test-key',
    }));
  });

  it('只讀既有候選池 owner facts，原樣顯示聯絡、回覆與意願狀態，不觸發 mutation', async () => {
    mocks.query.mockResolvedValue(pool());
    render(<OrderCandidateContactStatusPanel caseNo="CASE-CONTACT" />);

    // 候選清單在掛載後自動查詢。

    await waitFor(() => expect(mocks.query).toHaveBeenCalledWith('CASE-CONTACT', { signal: expect.any(AbortSignal) }));
    expect(await screen.findByText('未設定 月嫂甲')).toBeInTheDocument();
    expect(screen.getByText('願意承接')).toBeInTheDocument();
    expect(screen.getByText('已發送 · 2026-09-03 08:05')).toBeInTheDocument();
    expect(screen.getByText('發送未完成 · 2026-09-03 08:06')).toBeInTheDocument();
    expect(screen.getByText('未設定 月嫂乙')).toBeInTheDocument();
    expect(screen.getByText('已選定')).toBeInTheDocument();
    expect(screen.getByText('回覆說明：日期不合')).toBeInTheDocument();
    expect(screen.getByText('查看分開寄送紀錄')).toBeInTheDocument();
    expect(mocks.sendInformation).not.toHaveBeenCalled();
    expect(mocks.recordWillingness).not.toHaveBeenCalled();
    expect(mocks.addCandidates).not.toHaveBeenCalled();
  });

  it('人工意願寫入後回讀 owner facts，更新畫面並阻止再次記錄相同意願', async () => {
    const readback = pool('unwilling', '已電話確認但日期不合', 45);
    mocks.query.mockResolvedValueOnce(pool()).mockResolvedValueOnce(readback);
    mocks.recordWillingness.mockResolvedValue({ status: 'recorded', event_id: 45 });
    render(<OrderCandidateContactStatusPanel caseNo="CASE-CONTACT" />);

    // 候選清單在掛載後自動查詢。
    expect(await screen.findByText('未設定 月嫂甲')).toBeInTheDocument();
    fireEvent.click(screen.getAllByText('記錄電話或現場詢問結果')[0]!);

    fireEvent.change(screen.getByLabelText('詢問結果備註（未設定 月嫂甲）'), {
      target: { value: '已電話確認但日期不合' },
    });
    fireEvent.click(screen.getByRole('button', { name: '記錄 月嫂甲 無意願' }));

    await waitFor(() => expect(mocks.recordWillingness).toHaveBeenCalledWith({
      caseNo: 'CASE-CONTACT',
      candidateId: 17,
      willingness: 'unwilling',
      reason: '已電話確認但日期不合',
      actor: 'operator-1',
      eventKey: 'candidate-willingness-test-key',
    }));
    await waitFor(() => expect(mocks.query).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('回覆已儲存。')).toBeInTheDocument();
    expect(screen.getByText('回覆說明：已電話確認但日期不合')).toBeInTheDocument();

    const sameWillingnessButton = screen.getByRole('button', { name: '記錄 月嫂甲 無意願' });
    expect(sameWillingnessButton).toBeDisabled();
    fireEvent.click(sameWillingnessButton);
    expect(mocks.recordWillingness).toHaveBeenCalledTimes(1);
    expect(mocks.sendInformation).not.toHaveBeenCalled();
    expect(mocks.addCandidates).not.toHaveBeenCalled();
  });

  it('寫入後回讀的意願不一致時 fail closed，不宣告成功', async () => {
    mocks.query.mockResolvedValueOnce(pool()).mockResolvedValueOnce(pool());
    mocks.recordWillingness.mockResolvedValue({ status: 'recorded', event_id: 46 });
    render(<OrderCandidateContactStatusPanel caseNo="CASE-CONTACT" />);

    // 候選清單在掛載後自動查詢。
    expect(await screen.findByText('未設定 月嫂甲')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('詢問結果備註（未設定 月嫂甲）'), {
      target: { value: '日期不合' },
    });
    fireEvent.click(screen.getByRole('button', { name: '記錄 月嫂甲 無意願' }));

    expect(await screen.findByText('目前無法確認回覆是否已儲存，請重新讀取最新結果。')).toBeInTheDocument();
    expect(screen.queryByText('回覆已儲存。')).not.toBeInTheDocument();
    expect(mocks.query).toHaveBeenCalledTimes(2);
    expect(mocks.recordWillingness).toHaveBeenCalledTimes(1);
    expect(mocks.sendInformation).not.toHaveBeenCalled();
  });

  it.each([
    { generation: 1, assignments: [{ staff_id: 8892, service_dates: ['2026-09-03', '2026-09-01'] }, { staff_id: 8893, service_dates: ['2026-09-03'] }], expectedOfficialDates: '2026-09-01、2026-09-03' },
    { generation: 1, assignments: [{ staff_id: 8892, service_dates: [] }], expectedOfficialDates: null },
    { generation: 0, assignments: [{ staff_id: 8892 }], expectedOfficialDates: null },
  ])('正式安排未備妥候選日期時保留原守門及核對指引 (%j)', async ({ generation, assignments, expectedOfficialDates }) => {
    const caseNo = 'CASE-FORMAL-GUIDANCE';
    const onAddCandidates = vi.fn();
    const versions = { case_no: caseNo, order_version: 1, scheduling_version: 1 };
    mocks.query.mockResolvedValue({ pool_id: 1, case_no: caseNo, candidates: [] });
    mocks.previewCaseInformation.mockResolvedValue({ send_allowed: false, start_date: '2026-09-01' });
    mocks.previewCaseWeeklyService.mockResolvedValue(null);
    mocks.getOrderTerms.mockResolvedValue({ ...versions, assignments, scheduling_generation: generation, confirmed_service_dates: ['2026-09-02'] });
    mocks.getOrderCalendarDetail.mockResolvedValue({ case_no: caseNo, service_mode: '人工排休' });
    mocks.getServiceDates.mockResolvedValue({ ...versions, current_dates: [], contracted_service_days: 5 });
    render(<OrderCandidateContactStatusPanel caseNo={caseNo} presentation="workbench" onAddCandidates={onAddCandidates} />);
    expect(await screen.findByText(/目前已有正式安排，這裡的預計日期不能修改/)).toBeVisible();
    expect(screen.getByText(/目前已有正式安排，這裡的預計日期不能修改/)).toHaveTextContent('服務前更換月嫂');
    expect(screen.getByText(/目前已有正式安排，這裡的預計日期不能修改/)).toHaveTextContent('多月嫂排班');
    const officialDates = screen.queryByRole('region', { name: '正式服務日期（唯讀）' });
    if (expectedOfficialDates) {
      expect(officialDates).toHaveTextContent(expectedOfficialDates);
      expect(officialDates).toHaveTextContent('共 2 個日期');
      expect(officialDates).not.toHaveTextContent('2026-09-02');
    } else {
      expect(officialDates).not.toBeInTheDocument();
      expect(screen.getByText(/尚未讀到完整的正式班表日期/)).toBeVisible();
    }
    expect(screen.queryByText(/如果是連續服務/)).not.toBeInTheDocument();
    expect(screen.getByRole('group', { name: '人工選定休假星期' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
    const add = screen.getByRole('button', { name: '新增候選月嫂' });
    expect(add).toBeDisabled();
    fireEvent.click(add);
    expect(onAddCandidates).not.toHaveBeenCalled();
    expect(screen.getByText('需先存步驟 1 日期')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: '展開案件資訊預覽' }));
    expect(screen.getByText(/服務日期尚未備妥/)).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: '保存預計日期' }));
    expect(mocks.previewServiceDates).not.toHaveBeenCalled();
    expect(mocks.applyServiceDates).not.toHaveBeenCalled();
    expect(mocks.calculate).not.toHaveBeenCalled();
    expect(mocks.addCandidates).not.toHaveBeenCalled();
  });

  it.each([0, 1])('無正式指派（generation=%i）且日期未確認時仍可選休假星期，新增候選仍禁用', async generation => {
    const caseNo = 'CASE-NORMAL-GUIDANCE';
    const versions = { case_no: caseNo, order_version: 1, scheduling_version: 1 };
    mocks.query.mockResolvedValue({ pool_id: 1, case_no: caseNo, candidates: [] });
    mocks.previewCaseInformation.mockResolvedValue({ send_allowed: false, start_date: '2026-09-01' });
    mocks.previewCaseWeeklyService.mockResolvedValue(null);
    mocks.getOrderTerms.mockResolvedValue({ ...versions, assignments: [], scheduling_generation: generation });
    mocks.getOrderCalendarDetail.mockResolvedValue({ case_no: caseNo, service_mode: '人工排休' });
    mocks.getServiceDates.mockResolvedValue({ ...versions, current_dates: [], contracted_service_days: 5 });
    render(<OrderCandidateContactStatusPanel caseNo={caseNo} presentation="workbench" onAddCandidates={vi.fn()} />);
    expect(await screen.findByText(/如果是連續服務/)).toBeVisible();
    expect(screen.queryByText(/目前已有正式安排，這裡的預計日期不能修改/)).not.toBeInTheDocument();
    expect(screen.queryByText(/尚未讀到完整的正式班表日期/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '無固定週休' })).toBeEnabled();
    expect(screen.getByRole('group', { name: '人工選定休假星期' })).toBeEnabled();
    expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '新增候選月嫂' })).toBeDisabled();
    expect(screen.getByText('需先存步驟 1 日期')).toBeVisible();
    expect(mocks.addCandidates).not.toHaveBeenCalled();
  });

  it.each([0, 1])('無正式指派（generation=%i）時經實際候選日期入口確認保存並重新讀取 owner 日期', async generation => {
    // Synthetic owner state: actual adapter/store path, not a database integration test.
    const caseNo = 'CASE-NORMAL-SAVE-READBACK';
    const versions = { case_no: caseNo, order_version: 1, scheduling_version: 1 };
    const planned = ['2026-09-01', '2026-09-02'];
    let stored: string[] = [];
    let confirmedVersion: number | null = null;
    mocks.query.mockResolvedValue({ pool_id: 1, case_no: caseNo, candidates: [] });
    mocks.previewCaseInformation.mockImplementation(async () => ({ send_allowed: confirmedVersion !== null, start_date: planned[0] }));
    mocks.previewCaseWeeklyService.mockResolvedValue(null);
    mocks.getOrderTerms.mockResolvedValue({ ...versions, assignments: [], scheduling_generation: generation });
    mocks.getOrderCalendarDetail.mockResolvedValue({ case_no: caseNo, service_mode: '人工排休' });
    mocks.getServiceDates.mockImplementation(async () => ({
      ...versions, contracted_service_days: 2, current_dates: [...stored], current_version: confirmedVersion,
      suggested_dates: [], selectable_dates: planned, bound_staff: [], arrangement_pending: false,
    }));
    mocks.calculate.mockResolvedValue({
      actual_start_date: planned[0], actual_end_date: planned[1], target_service_days: 2,
      total_calendar_days: 2, actual_work_days_count: 2, rest_days_count: 0,
      national_holidays_found: [], weekly_stats: [],
      day_by_day: planned.map((date, index) => ({ date, day_num: index + 1, is_work_day: true, is_rest_day: false, holiday_name: null })),
    });
    const fingerprint = 'synthetic-preview-fingerprint';
    mocks.previewServiceDates.mockResolvedValue({
      ...versions, current_version: null, service_dates: planned, weeks: [], preview_fingerprint: fingerprint,
    });
    mocks.applyServiceDates.mockImplementation(async (_caseNo, payload) => {
      stored = [...payload.service_dates];
      confirmedVersion = 1;
      return { ...versions, confirmed_version: 1, service_dates: [...stored], preview_fingerprint: fingerprint };
    });
    const onAddCandidates = vi.fn();
    const first = render(<OrderCandidateContactStatusPanel caseNo={caseNo} presentation="workbench" onAddCandidates={onAddCandidates} />);
    expect(await screen.findByText(/如果是連續服務/)).toBeVisible();
    const save = screen.getByRole('button', { name: '保存預計日期' });
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '無固定週休' }));
    await waitFor(() => expect(save).toBeEnabled());
    expect(stored).toEqual([]);
    fireEvent.click(save);
    await waitFor(() => expect(mocks.applyServiceDates).toHaveBeenCalledTimes(1));
    expect(mocks.applyServiceDates).toHaveBeenCalledWith(caseNo, expect.objectContaining({
      service_dates: planned, expected_order_version: 1, expected_scheduling_version: 1, preview_fingerprint: fingerprint,
    }), expect.objectContaining({ idempotencyKey: expect.any(String) }));
    await waitFor(() => expect(screen.getByRole('button', { name: '新增候選月嫂' })).toBeEnabled());
    expect(screen.queryByText('需先存步驟 1 日期')).not.toBeInTheDocument();
    expect(stored).toEqual(planned);
    expect(mocks.getServiceDates.mock.calls.length).toBeGreaterThanOrEqual(3);
    expect(save).toBeDisabled();
    first.unmount();
    render(<OrderCandidateContactStatusPanel caseNo={caseNo} presentation="workbench" onAddCandidates={onAddCandidates} />);
    await waitFor(() => expect(screen.getByRole('button', { name: '新增候選月嫂' })).toBeEnabled());
    expect(screen.getByRole('button', { name: '保存預計日期' })).toBeDisabled();
    expect(mocks.applyServiceDates).toHaveBeenCalledTimes(1);
    expect(mocks.addCandidates).not.toHaveBeenCalled();
  });

  it('owner query 不可用時顯示阻塞，不用其他來源猜測狀態', async () => {
    mocks.query.mockRejectedValue(new Error('candidate pool unavailable'));
    render(<OrderCandidateContactStatusPanel caseNo="CASE-CONTACT" />);

    // 候選清單在掛載後自動查詢。

    expect(await screen.findByText('candidate pool unavailable')).toBeInTheDocument();
    expect(screen.getByText('候選聯絡狀態不可用')).toBeInTheDocument();
    expect(mocks.sendInformation).not.toHaveBeenCalled();
    expect(mocks.recordWillingness).not.toHaveBeenCalled();
  });
});
