/**
 * File: reports_query_page.test.tsx
 * Description: 驗證 ReportsPage 週報三分頁、季度／年度 regression、XLSX 與 stale 狀態清除。
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { subsidyReportQueryClient } from '../api/reports/subsidy_report_query_client';
import { subsidyReportExportClient } from '../api/reports/subsidy_report_export_client';
import { weeklyOperationsReportExportClient } from '../api/reports/weekly_operations_report_export_client';
import { weeklyOperationsReportQueryClient } from '../api/reports/weekly_operations_report_query_client';
import { weeklyReportMetricsClient } from '../api/reports/weekly_report_metrics_client';
import { UnsavedChangesProvider } from '../components/UnsavedChanges';
import { ReportsPage } from '../pages/ReportsPage';
import { FinanceGovernmentSubsidyList } from '../components/FinanceGovernmentSubsidyList';
import { SUBSIDY_REPORT_RESPONSE } from './fixtures/reports/subsidy_report_query_contract_fixtures';
import { WEEKLY_OPERATIONS_REPORT } from './fixtures/reports/weekly_operations_report_contract_fixtures';
describe('ReportsPage query-only presentation', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(subsidyReportQueryClient, 'query').mockImplementation(async (query) => ({ ...SUBSIDY_REPORT_RESPONSE.data, period_kind: query.kind, application_year: query.applicationYear, quarter: query.kind === 'quarterly' ? query.quarter : null }));
    vi.spyOn(subsidyReportExportClient, 'download').mockResolvedValue({ blob: new Blob(['xlsx']), filename: 'report.xlsx' });
    vi.spyOn(weeklyOperationsReportQueryClient, 'query').mockImplementation(async (startDate, endDate) => ({
      ...WEEKLY_OPERATIONS_REPORT,
      period: { ...WEEKLY_OPERATIONS_REPORT.period, start_date: startDate, end_date: endDate, period_label: `${startDate}～${endDate}` },
      service_rows: WEEKLY_OPERATIONS_REPORT.service_rows.map((row) => ({ ...row, period_start_date: startDate, period_end_date: endDate })),
    }));
    vi.spyOn(weeklyOperationsReportExportClient, 'download').mockResolvedValue({ blob: new Blob(['xlsx']), filename: 'weekly.xlsx' });
    vi.spyOn(weeklyReportMetricsClient, 'save').mockImplementation(async (weekStartDate, values) => ({
      week_start_date: weekStartDate,
      week_end_date: weekStartDate === '2026-08-17' ? '2026-08-23' : '2026-08-30',
      ...values,
      updated_at: '2026-08-24T09:00:00+08:00',
    }));
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:report');
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  });
  afterEach(() => { vi.useRealTimers(); });

  it('營運只留兩分頁，帳務唯一入口保留三種補助欄位與完整 XLSX', async () => {
    vi.setSystemTime(new Date('2026-08-19T04:00:00Z'));
    render(<ReportsPage />);
    await screen.findByRole('table', { name: '週報案件受理總表' });
    expect(screen.getByRole('region', { name: '營運報表查詢工作區' })).toBeInTheDocument();
    expect(screen.queryByRole('complementary', { name: '資料品質待補正' })).not.toBeInTheDocument();
    expect(screen.queryByRole('columnheader', { name: '資料品質' })).not.toBeInTheDocument();
    expect(screen.getAllByText('未登錄／待補正').length).toBeGreaterThan(1);
    expect(screen.getAllByRole('tab')).toHaveLength(2);
    expect(screen.queryByRole('tab', {name:'補助案件統計表'})).not.toBeInTheDocument();
    expect(screen.getByRole('link', {name:'前往政府補助清單 →'})).toHaveAttribute('href','#finance?tab=government-list');
    cleanup();
    const openCase=vi.fn();
    render(<FinanceGovernmentSubsidyList onCase={openCase}/>);
    await screen.findByRole('table', {name:'一般市民補助案件統計明細'});

    const weeklySubsidyTable = screen.getByRole('table', { name: '一般市民補助案件統計明細' });
    expect(within(weeklySubsidyTable).getAllByRole('columnheader').map((cell) => cell.textContent)).toEqual([
      '序號', '案件編號', '年度與身分', '年度接案', '訂單號碼', '起日', '訖日', '補助時數', '補助天數', '每日服務時數',
      '補助款金額', '單價', '結案', '年度季度', '區域', '客戶姓名', '綁定的月嫂姓名',
    ]);
    expect(within(weeklySubsidyTable).getAllByText('CASE-RPT-001')).toHaveLength(2);
    expect(within(weeklySubsidyTable).getByText('(114)一般市民')).toBeInTheDocument();
    expect(within(weeklySubsidyTable).getByText('2026年第三季')).toBeInTheDocument();
    expect(within(weeklySubsidyTable).getByText('王**')).toBeInTheDocument();
    expect(within(weeklySubsidyTable).getByText('陳**')).toBeInTheDocument();
    expect(within(weeklySubsidyTable).queryByText('A*********')).not.toBeInTheDocument();
    expect(screen.getAllByText('NT$ 12,000').length).toBeGreaterThan(0);
    expect(screen.getByText('2026-01-01～2026-12-31')).toBeInTheDocument();
    expect(screen.queryByText(/年初至本週/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', {name:'開啟案件 CASE-RPT-001'}));
    expect(openCase).toHaveBeenCalledWith('CASE-RPT-001');
    expect(screen.queryByText('正式政府格式待確認')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '下載營運報表 XLSX' }));
    await waitFor(() => expect(weeklyOperationsReportExportClient.download).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('XLSX 已產生並開始下載。')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'quarterly' } });
    await waitFor(() => expect(subsidyReportQueryClient.query).toHaveBeenCalledTimes(1));
    expect(screen.getByText('CASE-RPT-001')).toBeInTheDocument();
    const quarterlyTable = screen.getByRole('table', { name: '一般市民季度補助明細' });
    expect(within(quarterlyTable).getAllByRole('columnheader').map((cell) => cell.textContent)).toEqual([
      '序號', '市府訂單號碼', '補助資格', '服務開始', '服務結束', '補助時數', '補助天數',
      '服務天數', '補助款金額', '單價', '雇主', '服務人員', '身分證字號', '地址', '簽領',
    ]);
    expect(within(quarterlyTable).getByText('未設定 陳**')).toBeInTheDocument();
    expect(within(quarterlyTable).getByText('A*********')).toBeInTheDocument();
    const quarterlyExport = document.querySelector('[data-control-id="reports.export.quarterly-xlsx"]') as HTMLButtonElement;
    fireEvent.click(quarterlyExport);
    await waitFor(() => expect(subsidyReportExportClient.download).toHaveBeenCalledWith(expect.objectContaining({ kind: 'quarterly' }), expect.any(AbortSignal)));

    fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'annual' } });
    await waitFor(() => expect(subsidyReportQueryClient.query).toHaveBeenCalledTimes(2));
    const annualTable = screen.getByRole('table', { name: '一般市民年度補助明細' });
    expect(within(annualTable).getAllByRole('columnheader').map((cell) => cell.textContent)).toEqual([
      '序號', '市府訂單號碼', '補助資格', '服務開始', '服務結束',
      '服務天數', '補助款金額', '單價', '雇主', '服務人員',
    ]);
    expect(within(annualTable).queryByRole('columnheader', { name: '身分證字號' })).not.toBeInTheDocument();
    expect(within(annualTable).getByText('未設定 陳**')).toBeInTheDocument();
    expect(document.querySelector('[data-control-id="reports.export.annual-xlsx"]')).toBeEnabled();
    expect(screen.queryByText(/未開放|後端尚未提供/)).not.toBeInTheDocument();
  });

  it('跨年週補助統計依查詢迄日年度，與後端口徑一致', async () => {
    vi.setSystemTime(new Date('2026-12-28T04:00:00Z'));
    render(<FinanceGovernmentSubsidyList onCase={vi.fn()} />);
    await screen.findByRole('table', { name: '一般市民補助案件統計明細' });
    expect(weeklyOperationsReportQueryClient.query).toHaveBeenCalledWith(
      '2026-12-28', '2027-01-03', expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(screen.getByText('2027-01-01～2027-12-31')).toBeInTheDocument();
    expect(screen.queryByText('2026-01-01～2026-12-31')).not.toBeInTheDocument();
  });

  it('WEEKLY-SUB-01 顯示未結案為空白、成立後未服務為結案與零補助，分區為 3 筆與 NT$ 24,000', async () => {
    const report = structuredClone(WEEKLY_OPERATIONS_REPORT);
    const general = report.subsidy_partitions[0];
    const servedClosed = { ...general.rows[0], case_no: '115000007', application_roc_year: 115 };
    const servedOpen = {
      ...servedClosed, serial_number: 2, case_no: '115000008', reconciliation_status: '',
    };
    const unserved = {
      ...servedClosed, serial_number: 3, case_no: '115000099',
      subsidy_hours: '0', subsidy_days: '0.00', service_days: 0,
      subsidy_amount_ntd: 0, unit_price_ntd: 0, reconciliation_status: '結案',
    };
    general.rows = [servedClosed, servedOpen, unserved];
    general.row_count = 3;
    general.total_amount_ntd = 24000;
    vi.mocked(weeklyOperationsReportQueryClient.query).mockResolvedValue(report);

    render(<FinanceGovernmentSubsidyList onCase={vi.fn()} />);
    const table = await screen.findByRole('table', { name: '一般市民補助案件統計明細' });
    expect(within(table).getAllByRole('row')).toHaveLength(4);
    expect(screen.getByText('3筆｜NT$ 24,000')).toBeInTheDocument();
    const openCells = within(within(table).getByRole('row', { name: /115000008/ })).getAllByRole('cell').map((cell) => cell.textContent);
    expect(openCells[12]).toBe('');
    const unservedCells = within(within(table).getByRole('row', { name: /115000099/ })).getAllByRole('cell').map((cell) => cell.textContent);
    expect([unservedCells[7], unservedCells[8], unservedCells[10], unservedCells[12]]).toEqual(['0', '0.00', 'NT$ 0', '結案']);
  });

  it('日期範圍與 reload 變更會清除 stale export success', async () => {
    render(<ReportsPage />);
    await screen.findByRole('table', { name: '週報案件受理總表' });
    fireEvent.click(screen.getByRole('button', { name: '下載營運報表 XLSX' }));
    await screen.findByText('XLSX 已產生並開始下載。');

    const startInput = screen.getByLabelText('起日');
    expect(startInput).toHaveAttribute('type', 'date');
    fireEvent.change(startInput, { target: { value: '2026-08-13' } });
    expect(screen.queryByText('XLSX 已產生並開始下載。')).not.toBeInTheDocument();
    fireEvent.blur(startInput);
    await waitFor(() => expect(weeklyOperationsReportQueryClient.query).toHaveBeenLastCalledWith(
      '2026-08-13',
      expect.any(String),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    ));

    fireEvent.click(screen.getByRole('button', { name: '下載營運報表 XLSX' }));
    await screen.findByText('XLSX 已產生並開始下載。');
    fireEvent.click(screen.getByRole('button', { name: '重新載入' }));
    expect(screen.queryByText('XLSX 已產生並開始下載。')).not.toBeInTheDocument();
    await waitFor(() => expect(weeklyOperationsReportQueryClient.query).toHaveBeenCalledTimes(3));
  });

  it('手動日期範圍變更後保留選定期間', async () => {
    render(<ReportsPage />);
    await screen.findByRole('table', { name: '週報案件受理總表' });

    const startInput = screen.getByLabelText('起日') as HTMLInputElement;
    const endInput = screen.getByLabelText('迄日') as HTMLInputElement;
    fireEvent.change(startInput, { target: { value: '2026-08-20' } });
    fireEvent.blur(startInput);
    fireEvent.change(endInput, { target: { value: '2026-08-31' } });
    fireEvent.blur(endInput);

    await waitFor(() => expect(weeklyOperationsReportQueryClient.query).toHaveBeenLastCalledWith(
      '2026-08-20',
      '2026-08-31',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    ));
    expect(startInput.value).toBe('2026-08-20');
    expect(endInput.value).toBe('2026-08-31');
  });

  it.each(['起日', '迄日'])('%s 的年份未輸完時不送出跨千年查詢，離開欄位後才查詢', async (label) => {
    render(<ReportsPage />);
    await screen.findByRole('table', { name: '週報案件受理總表' });
    fireEvent.change(screen.getByLabelText('起日'), {target:{value:'2026-08-17'}});
    fireEvent.change(screen.getByLabelText('迄日'), {target:{value:'2026-08-23'}});
    fireEvent.blur(screen.getByLabelText('迄日'));
    await waitFor(()=>expect(weeklyOperationsReportQueryClient.query).toHaveBeenLastCalledWith('2026-08-17','2026-08-23',expect.any(Object)));
    const input = screen.getByLabelText(label);
    const initialCalls = vi.mocked(weeklyOperationsReportQueryClient.query).mock.calls.length;
    for (const year of ['0002', '0020', '0202', '2026']) {
      fireEvent.change(input, { target: { value: `${year}-08-21` } });
      await act(async () => { await Promise.resolve(); });
      expect(weeklyOperationsReportQueryClient.query).toHaveBeenCalledTimes(initialCalls);
    }
    fireEvent.blur(input);
    await waitFor(() => expect(weeklyOperationsReportQueryClient.query).toHaveBeenCalledTimes(initialCalls + 1));
    expect(vi.mocked(weeklyOperationsReportQueryClient.query).mock.lastCall?.[label === '起日' ? 0 : 1]).toBe('2026-08-21');
  });

  it('scope 變更後忽略舊週報 export completion', async () => {
    let resolveExport!: (artifact: { blob: Blob; filename: string }) => void;
    vi.mocked(weeklyOperationsReportExportClient.download).mockImplementation(
      () => new Promise((resolve) => { resolveExport = resolve; }),
    );
    render(<FinanceGovernmentSubsidyList onCase={vi.fn()}/>);
    await screen.findByRole('table', { name: '一般市民補助案件統計明細' });

    fireEvent.click(screen.getByRole('button', { name: '下載營運報表 XLSX' }));
    expect(screen.getByRole('button', { name: '正在產生 XLSX…' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'annual' } });

    await act(async () => {
      resolveExport({ blob: new Blob(['old-xlsx']), filename: 'old-report.xlsx' });
    });
    expect(screen.queryByText('XLSX 已產生並開始下載。')).not.toBeInTheDocument();
    expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();
  });

  it('可按星期一所屬週次儲存推廣與詢問，下載只帶查詢日期', async () => {
    render(<ReportsPage />);
    await screen.findByRole('table', { name: '週報案件受理總表' });

    const promoInput = screen.getAllByLabelText('推廣次數')[0] as HTMLInputElement;
    const inqInput = screen.getAllByLabelText('詢問人次')[0] as HTMLInputElement;
    fireEvent.change(promoInput, { target: { value: '15' } });
    fireEvent.change(inqInput, { target: { value: '42' } });

    fireEvent.click(screen.getAllByRole('button', { name: '儲存此週' })[0]);
    await waitFor(() => expect(weeklyReportMetricsClient.save).toHaveBeenCalledWith(
      '2026-08-17',
      { promotion_count: 15, inquiry_count: 42 },
    ));

    await waitFor(() => expect(screen.getByRole('button', {name:'下載營運報表 XLSX'})).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '下載營運報表 XLSX' }));
    await waitFor(() => expect(weeklyOperationsReportExportClient.download).toHaveBeenCalledWith(
      expect.any(String),
      expect.any(String),
      expect.any(AbortSignal),
    ));

    expect(screen.queryByLabelText('報表範圍')).not.toBeInTheDocument();
    expect(screen.getByRole('link', {name:'前往政府補助清單 →'})).toBeInTheDocument();
    expect(screen.queryByText('下載核銷含印領清冊 (雙分頁)')).not.toBeInTheDocument();
  });
  it('reads back the saved week without losing an unsubmitted change to a different week', async () => {
    const query = vi.mocked(weeklyOperationsReportQueryClient.query);
    const readReport = query.getMockImplementation()!;
    let stored = WEEKLY_OPERATIONS_REPORT.weekly_metrics;
    query.mockImplementation(async (...args) => ({ ...await readReport(...args), weekly_metrics: stored }));
    vi.mocked(weeklyReportMetricsClient.save).mockImplementation(async (week, values) => {
      const saved = { ...stored.find(row => row.week_start_date === week)!, ...values };
      stored = stored.map(row => row.week_start_date === week ? saved : row);
      return saved;
    });

    render(<ReportsPage />);
    const first = await screen.findByRole('group', { name: '2026-08-17～2026-08-23' });
    const nextWeek = () => screen.getByRole('group', { name: '2026-08-24～2026-08-30' });
    fireEvent.change(within(first).getByLabelText('推廣次數'), { target: { value: '15' } });
    fireEvent.change(within(nextWeek()).getByLabelText('詢問人次'), { target: { value: '42' } });
    fireEvent.click(within(first).getByRole('button', { name: '儲存此週' }));

    expect(await screen.findByRole('cell', { name: '推廣次數：15' })).toBeInTheDocument();
    expect(within(nextWeek()).getByLabelText('詢問人次')).toHaveValue(42);
    expect(weeklyReportMetricsClient.save).toHaveBeenCalledTimes(1);
    expect(stored[1].inquiry_count).toBe(0);
    fireEvent.click(within(nextWeek()).getByRole('button', { name: '儲存此週' }));
    await waitFor(() => expect(weeklyReportMetricsClient.save).toHaveBeenLastCalledWith('2026-08-24', { promotion_count: null, inquiry_count: 42 }));
    expect(stored.map(row => [row.promotion_count, row.inquiry_count])).toEqual([[15, 8], [null, 42]]);
  });

  it('keeps the acknowledged week and other drafts visible if refreshing the report fails', async () => {
    render(<ReportsPage />);
    const first = await screen.findByRole('group', { name: '2026-08-17～2026-08-23' });
    const next = screen.getByRole('group', { name: '2026-08-24～2026-08-30' });
    fireEvent.change(within(first).getByLabelText('推廣次數'), { target: { value: '15' } });
    fireEvent.change(within(next).getByLabelText('詢問人次'), { target: { value: '42' } });
    vi.mocked(weeklyOperationsReportQueryClient.query).mockRejectedValueOnce(new Error('目前無法重讀週報'));
    fireEvent.click(within(first).getByRole('button', { name: '儲存此週' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('目前無法重讀週報');
    expect(within(first).getByLabelText('推廣次數')).toHaveValue(15);
    expect(within(next).getByLabelText('詢問人次')).toHaveValue(42);
    const nextSave = within(next).getByRole('button', { name: '儲存此週' });
    expect(nextSave).toBeDisabled();
    fireEvent.click(nextSave);
    expect(weeklyReportMetricsClient.save).toHaveBeenCalledTimes(1);

    const query = vi.mocked(weeklyOperationsReportQueryClient.query);
    const read = query.getMockImplementation()!;
    query.mockImplementationOnce(async (...args) => ({
      ...await read(...args),
      weekly_metrics: WEEKLY_OPERATIONS_REPORT.weekly_metrics.map((row, index) =>
        index === 0 ? { ...row, promotion_count: 15 } : { ...row, promotion_count: 7 }),
    }));
    fireEvent.click(screen.getByRole('button', { name: '重試' }));
    await waitFor(() => expect(nextSave).toBeEnabled());
    expect(within(next).getByLabelText('推廣次數')).toHaveValue(7);
    expect(within(next).getByLabelText('詢問人次')).toHaveValue(42);
    fireEvent.click(nextSave);
    await waitFor(() => expect(weeklyReportMetricsClient.save).toHaveBeenLastCalledWith('2026-08-24', { promotion_count: 7, inquiry_count: 42 }));
  });
  it('preserves a weekly draft across disjoint date ranges without saving or discarding', async () => {
    const query = vi.mocked(weeklyOperationsReportQueryClient.query);
    const existing = query.getMockImplementation()!;
    const [weekA, weekB] = WEEKLY_OPERATIONS_REPORT.weekly_metrics;
    query.mockImplementation(async (...args) => ({
      ...await existing(...args),
      weekly_metrics: [args[0] === weekB.week_start_date ? weekB : weekA],
    }));
    render(<UnsavedChangesProvider><ReportsPage /></UnsavedChangesProvider>);
    const group = (week: typeof weekA) => ({ name: `${week.week_start_date}～${week.week_end_date}` });
    const setRange = (week: typeof weekA) => {
      fireEvent.change(screen.getByLabelText('起日'), { target: { value: week.week_start_date } });
      const end = screen.getByLabelText('迄日');
      fireEvent.change(end, { target: { value: week.week_end_date } });
      fireEvent.blur(end);
    };

    setRange(weekA);
    await waitFor(() => expect(query).toHaveBeenLastCalledWith(weekA.week_start_date, weekA.week_end_date, expect.anything()));
    const first = await screen.findByRole('group', group(weekA));
    fireEvent.change(within(first).getByLabelText('推廣次數'), { target: { value: '157' } });
    setRange(weekB);
    expect(screen.queryByRole('dialog', { name: '尚有未儲存的變更' })).not.toBeInTheDocument();
    expect(await screen.findByRole('group', group(weekB))).toBeInTheDocument();
    expect(screen.queryByRole('group', group(weekA))).not.toBeInTheDocument();
    setRange(weekA);
    const again = await screen.findByRole('group', group(weekA));
    expect(within(again).getByLabelText('推廣次數')).toHaveValue(157);
    expect(weeklyReportMetricsClient.save).not.toHaveBeenCalled();
  });
  it('asks before discarding a weekly metrics draft on manual reload', async () => {
    render(<UnsavedChangesProvider><ReportsPage /></UnsavedChangesProvider>);
    const input = (await screen.findAllByLabelText('推廣次數'))[0];
    const queries = vi.mocked(weeklyOperationsReportQueryClient.query).mock.calls.length;
    fireEvent.change(input, { target: { value: '15' } });
    fireEvent.click(screen.getByRole('button', { name: '重新載入' }));
    const dialog = await screen.findByRole('dialog', { name: '尚有未儲存的變更' });
    expect(weeklyOperationsReportQueryClient.query).toHaveBeenCalledTimes(queries);
    fireEvent.click(within(dialog).getByRole('button', { name: '繼續編輯' }));
    expect(input).toHaveValue(15);
    fireEvent.click(screen.getByRole('button', { name: '重新載入' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: /捨棄/ }));
    expect((await screen.findAllByLabelText('推廣次數'))[0]).toHaveValue(12);
    expect(weeklyReportMetricsClient.save).not.toHaveBeenCalled();
  });
  it('same report filters retain ready data and case refresh preserves the selected year and quarter', async () => {
    const onCase=vi.fn();
    const view=render(<FinanceGovernmentSubsidyList onCase={onCase} revision={0}/>);
    await screen.findByRole('table',{name:'一般市民補助案件統計明細'});
    fireEvent.change(screen.getByLabelText('報表範圍'),{target:{value:'quarterly'}});
    await screen.findByRole('table',{name:'一般市民季度補助明細'});
    fireEvent.change(screen.getByLabelText('年度'),{target:{value:'2025'}});
    await screen.findByText('2025 Q'+Math.ceil((new Date().getMonth()+1)/3));
    fireEvent.change(screen.getByLabelText('季度'),{target:{value:'2'}});
    await screen.findByText('2025 Q2');
    const calls=vi.mocked(subsidyReportQueryClient.query).mock.calls.length;
    fireEvent.change(screen.getByLabelText('年度'),{target:{value:'2025'}});
    fireEvent.change(screen.getByLabelText('季度'),{target:{value:'2'}});
    expect(screen.getByRole('table',{name:'一般市民季度補助明細'})).toBeInTheDocument();
    expect(screen.getByRole('button',{name:'匯出 XLSX'})).toBeEnabled();
    expect(subsidyReportQueryClient.query).toHaveBeenCalledTimes(calls);
    view.rerender(<FinanceGovernmentSubsidyList onCase={onCase} revision={1}/>);
    await waitFor(()=>expect(subsidyReportQueryClient.query).toHaveBeenCalledTimes(calls+1));
    await screen.findByText('2025 Q2');
    expect(screen.getByLabelText('年度')).toHaveValue(2025);
    expect(screen.getByLabelText('季度')).toHaveValue('2');
    expect(screen.getByRole('button',{name:'匯出 XLSX'})).toBeEnabled();
  });

  it('補助案件統計表多月嫂共同顯示且不帶工會編號', async () => {
    const report = structuredClone(WEEKLY_OPERATIONS_REPORT);
    report.subsidy_partitions[0].rows[0] = {
      ...report.subsidy_partitions[0].rows[0],
      employer_name: '林小美',
      staff_name: '王月嫂',
      staff_union_no: 'U-009',
      assigned_staff_names: ['王月嫂', '陳月嫂'],
    };
    vi.mocked(weeklyOperationsReportQueryClient.query).mockResolvedValue(report);

    render(<FinanceGovernmentSubsidyList onCase={vi.fn()} />);
    const table = await screen.findByRole('table', { name: '一般市民補助案件統計明細' });
    const cells = within(within(table).getByRole('row', { name: /CASE-RPT-001/ }))
      .getAllByRole('cell')
      .map((cell) => cell.textContent);
    expect(cells[15]).toBe('林小美');
    expect(cells[16]).toBe('王月嫂、陳月嫂');
    expect(within(table).queryByText(/U-009/)).not.toBeInTheDocument();
  });

});
