import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { StaffPerformancePanel } from '../../../../../../../components/reports/StaffPerformancePanel';
import { staffPerformanceClient, type StaffPerformanceReport } from '../../../../../../../api/reports/staff_performance_client';
import { ApiDecodeError, ApiHttpError, ApiNetworkError } from '../../../../../../../api/shared/typed_errors';
import { performanceFixture, sourceTotals } from './staff_performance_fixture';

beforeEach(() => {
  vi.restoreAllMocks();
  vi.useFakeTimers({ toFake: ['Date'] }); vi.setSystemTime(new Date('2026-11-04T02:00:00Z'));
  vi.spyOn(staffPerformanceClient, 'query').mockImplementation(async filters => performanceFixture(filters));
  vi.spyOn(staffPerformanceClient, 'download').mockResolvedValue({ blob: new Blob(['xlsx']), filename: 'performance.xlsx' });
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:performance');
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  vi.spyOn(HTMLDialogElement.prototype, 'showModal').mockImplementation(function (this: HTMLDialogElement) { this.open = true; });
  vi.spyOn(HTMLDialogElement.prototype, 'close').mockImplementation(function (this: HTMLDialogElement) { this.open = false; });
});
afterEach(() => vi.useRealTimers());

describe('staff performance accepted UI', () => {
  it('uses a naturally sorted numbered dropdown and removes explanatory notices', async () => {
    render(<StaffPerformancePanel />);
    await screen.findByRole('table', { name: '月嫂表現比較' });
    const selector = screen.getByRole('combobox', { name: '月嫂' });
    expect(within(selector).getAllByRole('option').map(option => option.textContent)).toEqual(['全部月嫂', 'U2 甲月嫂', 'U10 乙月嫂']);
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(screen.queryByText(/統計口徑|示意資料|不代表實際/)).not.toBeInTheDocument();
    fireEvent.change(selector, { target: { value: '2' } });
    await waitFor(() => expect(staffPerformanceClient.query).toHaveBeenLastCalledWith(expect.objectContaining({ staff_id: 2 }), expect.any(AbortSignal)));
    const table = await screen.findByRole('table', { name: '月嫂表現比較' });
    expect(within(table).getByRole('button', { name: '乙月嫂' })).toBeInTheDocument();
  });

  it('keeps cohort ranks for all staff but does not invent first place for filtered staff', async () => {
    render(<StaffPerformancePanel />);
    const all = await screen.findByRole('table', { name: '月嫂表現比較' });
    const row = within(all).getByRole('button', { name: '乙月嫂' }).closest('tr')!;
    expect(within(row).getAllByRole('cell')[0]).toHaveTextContent('2');
    fireEvent.change(screen.getByRole('combobox', { name: '月嫂' }), { target: { value: '2' } });
    const filtered = await screen.findByRole('table', { name: '月嫂表現比較' });
    expect(screen.queryByRole('heading', { name: '月嫂表現排行' })).not.toBeInTheDocument();
    expect(within(filtered).queryByRole('columnheader', { name: '排名' })).not.toBeInTheDocument();
    fireEvent.click(within(filtered).getByRole('button', { name: '乙月嫂' }));
    const detail = screen.getByRole('dialog', { name: 'U10 乙月嫂' });
    expect(within(detail).queryByText(/第 \d+ 名/)).not.toBeInTheDocument();
    expect(within(detail).getByRole('cell', { name: '8' })).toBeInTheDocument();
  });

  it('does not rank the only effective caregiver among all staff', async () => {
    const report = performanceFixture();
    const [primary, inactive] = report.rows;
    const totals = sourceTotals(1, 16, 5600);
    vi.mocked(staffPerformanceClient.query).mockResolvedValueOnce({
      ...report, service_staff_count: 1, totals,
      rows: [{ ...primary, totals }, { ...inactive, totals: sourceTotals(0, 0, 0) }],
    });
    render(<StaffPerformancePanel />);
    const table = await screen.findByRole('table', { name: '月嫂表現比較' });
    expect(screen.queryByRole('heading', { name: '月嫂表現排行' })).not.toBeInTheDocument();
    expect(within(table).queryByRole('columnheader', { name: '排名' })).not.toBeInTheDocument();
    expect(within(table).getByRole('cell', { name: /^NT\$ 5,600/ })).toBeInTheDocument();
    fireEvent.click(within(table).getByRole('button', { name: primary.staff_name }));
    expect(within(screen.getByRole('dialog')).queryByText(/第 \d+ 名/)).not.toBeInTheDocument();
  });

  it('switches periods, opens case details and exports the selected metric', async () => {
    render(<StaffPerformancePanel />);
    await screen.findByRole('table', { name: '月嫂表現比較' });
    fireEvent.click(screen.getByRole('button', { name: '季' }));
    await waitFor(() => expect(staffPerformanceClient.query).toHaveBeenLastCalledWith(expect.objectContaining({ period: 'quarter' }), expect.any(AbortSignal)));
    fireEvent.click(screen.getByRole('button', { name: '年' }));
    await waitFor(() => expect(staffPerformanceClient.query).toHaveBeenLastCalledWith(expect.objectContaining({ period: 'year' }), expect.any(AbortSignal)));
    await screen.findByRole('table', { name: '月嫂表現比較' });
    fireEvent.click(within(screen.getByRole('table', { name: '月嫂表現比較' })).getByRole('button', { name: '甲月嫂' }));
    const dialog = screen.getByRole('dialog', { name: 'U2 甲月嫂' });
    expect(within(dialog).getByText('PERF-001')).toHaveAttribute('href', '#order-workbench-v2?case=PERF-001');
    expect(within(dialog).getByRole('columnheader', { name: '服務工時（含歷史估算）' })).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: '關閉個人分析' }));
    fireEvent.click(screen.getByRole('columnheader', { name: '本期認列金額' }).querySelector('button')!);
    fireEvent.click(screen.getByRole('button', { name: '匯出 XLSX' }));
    await waitFor(() => expect(staffPerformanceClient.download).toHaveBeenCalledWith(expect.objectContaining({ period: 'year' }), 'total_amount_ntd', expect.any(AbortSignal)));
    expect(await screen.findByText('XLSX 已開始下載。')).toBeInTheDocument();
  });

  it('clears prior values and ignores late results after a period switch', async () => {
    let resolveFirst!: (value: StaffPerformanceReport) => void;
    vi.mocked(staffPerformanceClient.query).mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve; }));
    render(<StaffPerformancePanel />);
    fireEvent.click(screen.getByRole('button', { name: '年' }));
    await screen.findByRole('table', { name: '月嫂表現比較' });
    await act(async () => { resolveFirst({ ...performanceFixture(), rows: [], service_staff_count: 99 }); });
    expect(screen.getByText(/統計期間\s+2026年全年/)).toBeInTheDocument();
    expect(screen.queryByText('99')).not.toBeInTheDocument();
    expect(screen.getByRole('table', { name: '月嫂表現比較' })).toBeInTheDocument();
  });

  it('shows a query error and retries without showing old results', async () => {
    vi.mocked(staffPerformanceClient.query).mockRejectedValueOnce(new Error('分析暫時無法載入'));
    render(<StaffPerformancePanel />);
    expect(await screen.findByRole('alert')).toHaveTextContent('暫時無法讀取月嫂表現分析。請按「重新查詢」。');
    expect(screen.getByRole('button', { name: '匯出 XLSX' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '重新查詢' }));
    expect(await screen.findByRole('table', { name: '月嫂表現比較' })).toBeInTheDocument();
  });

  it('shows a safe typed query and export failure with their correlation IDs', async () => {
    const failure = (operation: 'query' | 'export') => new ApiHttpError(
      500, `staff_performance_${operation}_failed`, 'do not display the raw message', false, undefined,
      { category: 'internal', code: `staff_performance_${operation}_failed`,
        message: operation === 'query' ? '月嫂表現分析載入失敗，請重新查詢。' : '月嫂表現分析匯出失敗，請重試。',
        field_errors: [], domain_blockers: [], retryable: false, current_version: null, correlation_id: `report-${operation}-7` },
    );
    vi.mocked(staffPerformanceClient.query).mockRejectedValueOnce(failure('query'));
    vi.mocked(staffPerformanceClient.download).mockRejectedValueOnce(failure('export'));
    render(<StaffPerformancePanel />);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('staff_performance_query_failed');
    expect(alert).toHaveTextContent('report-query-7');
    expect(alert).not.toHaveTextContent('raw message');
    fireEvent.click(within(alert).getByRole('button', { name: '重新查詢' }));
    await screen.findByRole('table', { name: '月嫂表現比較' });
    fireEvent.click(screen.getByRole('button', { name: '匯出 XLSX' }));
    expect(await screen.findByText(/staff_performance_export_failed/)).toHaveTextContent('report-export-7');
    expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();
  });

  it.each([
    [new ApiDecodeError('raw data'), '回應格式異常'],
    [new ApiNetworkError('raw transport detail'), '連線失敗'],
  ])('distinguishes non-HTTP failures without exposing private details (%s)', async (cause, label) => {
    vi.mocked(staffPerformanceClient.query).mockRejectedValueOnce(cause);
    render(<StaffPerformancePanel />);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(label);
    expect(alert).not.toHaveTextContent('raw');
  });

  it('keeps a continuing worker in the hours ranking and shows original versus recognized amounts', async () => {
    render(<StaffPerformancePanel />);
    const table = await screen.findByRole('table', { name: '月嫂表現比較' });
    const secondary = within(table).getByRole('button', { name: '乙月嫂' }).closest('tr')!;
    const cells = within(secondary).getAllByRole('cell');
    expect(cells.map(cell => cell.firstChild?.textContent)).toEqual(['2', '乙月嫂', '0', '8', 'NT$ 0', '+100.0%', '查看明細 →']);
    expect(cells[2]).toHaveTextContent('粗估 0 件');
    expect(cells[3]).toHaveTextContent('細算 8 小時');
    expect(screen.getAllByRole('button', { name: /乙月嫂/ })).toHaveLength(2);
    fireEvent.click(within(secondary).getByRole('button', { name: '乙月嫂' }));
    const dialog = screen.getByRole('dialog', { name: 'U10 乙月嫂' });
    expect(within(dialog).getByRole('columnheader', { name: '整案總額' })).toBeInTheDocument();
    expect(within(dialog).getByRole('columnheader', { name: '本期認列金額' })).toBeInTheDocument();
    expect(within(dialog).getByText('NT$ 99,000')).toBeInTheDocument();
    expect(within(dialog).getByText('U2 甲月嫂')).toBeInTheDocument();
    expect(screen.queryByText(/每日/)).not.toBeInTheDocument();
  });

  it('shows an unknown case amount while keeping the service hours visible', async () => {
    const report = performanceFixture();
    const opening = report.rows[0].cases[0];
    opening.total_amount_ntd = null;
    opening.recognized_amount_ntd = null;
    vi.mocked(staffPerformanceClient.query).mockResolvedValueOnce(report);
    render(<StaffPerformancePanel />);
    const table = await screen.findByRole('table', { name: '月嫂表現比較' });
    fireEvent.click(within(table).getByRole('button', { name: '甲月嫂' }));
    const detail = screen.getByRole('link', { name: 'PERF-001' }).closest('tr')!;
    expect(within(detail).getAllByText('待確認')).toHaveLength(2);
    expect(within(detail).getByText('16.5')).toBeInTheDocument();
  });

  it('adds both sources while exposing a pending historical amount across the summary and drilldown', async () => {
    const report = performanceFixture();
    const primary = report.rows[0];
    const historical = { case_count: 1, service_hours: 4, total_amount_ntd: 0 };
    for (const totals of [report.totals, primary.totals]) {
      totals.case_count += 1;
      totals.service_hours += 4;
      totals.historical_estimate = historical;
      totals.missing_amount_case_count = 1;
    }
    primary.cases.push({ ...primary.cases[0], case_no: 'HIST-002', data_source: 'historical_estimate',
      work_days: 1, service_hours: 4, total_amount_ntd: null, recognized_amount_ntd: null });
    vi.mocked(staffPerformanceClient.query).mockResolvedValueOnce(report);
    render(<StaffPerformancePanel />);
    const summary = await screen.findByRole('region', { name: '本期摘要' });
    expect(within(summary).getByText('另 1 件待補')).toBeVisible();
    expect(within(summary).getByText(/細算 NT\$ 99,000｜粗估 NT\$ 0/)).toBeVisible();
    expect(screen.getByText('查看各期拆源數字')).toBeVisible();
    expect(screen.queryByRole('button', { name: /只看.*細算|只看.*粗估/ })).not.toBeInTheDocument();
    const table = screen.getByRole('table', { name: '月嫂表現比較' });
    fireEvent.click(within(table).getByRole('button', { name: '甲月嫂' }));
    const detail = screen.getByRole('link', { name: 'HIST-002' }).closest('tr')!;
    expect(within(detail).getByText('歷史粗估')).toBeVisible();
    expect(within(detail).getAllByText('待確認')).toHaveLength(2);
  });

  it('does not label continuing service as no service when new-case recognition is zero', async () => {
    render(<StaffPerformancePanel initialStaffId={2} />);
    await screen.findByRole('table', { name: '月嫂表現比較' });
    fireEvent.click(screen.getByRole('button', { name: '本期認列金額', pressed: false }));
    expect(screen.queryByRole('heading', { name: '月嫂表現排行' })).not.toBeInTheDocument();
    expect(screen.getByRole('img', { name: '本期認列金額趨勢' })).toBeInTheDocument();
    expect(screen.queryByText('本期沒有服務資料。')).not.toBeInTheDocument();
  });
});
