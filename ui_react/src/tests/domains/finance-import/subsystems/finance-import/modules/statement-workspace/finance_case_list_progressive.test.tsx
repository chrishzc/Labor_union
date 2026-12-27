import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { financeAccountingClient, type FinanceCaseListPage } from '../../../../../../../api/finance_import/finance_accounting_client';
import { FinanceCaseList } from '../../../../../../../components/FinanceCaseList';

function result(caseNos: string[], total: number, next: string | null, failures = 0): FinanceCaseListPage {
  return {
    total_count: total, next_cursor: next, unknown_timeline_count: 0, unresolved_accounting_count: failures, unresolved_accounting_case_nos: [],
    items: caseNos.map(case_no => ({
      order: {
        case_no, client_name: '同名客戶', order_status: '成立後未服務', staff_name: null,
        identity_status: '一般市民', start_date: null, end_date: null, actual_start_date: null,
        actual_end_date: null, service_days: null, total_employer_self_pay_payable: null,
      },
      accounting_read_failed: false,
      client_line_bound: false,
      client_line_name: null,
      accounting: {
        ongoing_completed: false, case_total_ntd: case_no.endsWith('021') ? 0 : 9007199254740993n,
        accounting_pending_reasons: [], scheme_pending_reason: null,
        has_formal_obligations: false, historical_stages: false, full_subsidy: false, estimate_stage: null,
        collection_progress: { stage: 'first', sources_complete: true, expected_ntd: 500,
          received_ntd: 100, remaining_ntd: 400, due_date: '2026-11-28' },
      },
    })),
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}
const search = () => screen.getByRole('button', { name: '查詢案件' });
const row = (id: string) => {
  const item = screen.getByRole('button', { name: id }).closest('tr');
  if (!item) throw new Error('Missing case row: ' + id);
  return item;
};
const staleText = '更新中，顯示上次資料';
const query = <T extends FinanceCaseListPage>(value: T) =>
  vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(value);

describe('Finance case list server-page generation and notice authority', () => {
  it('marks stale refresh rows accessibly until the replacement page arrives', async () => {
    const first = result(['CASE-001', 'CASE-021'], 2, null);
    const next = deferred<FinanceCaseListPage>();
    query(first).mockImplementationOnce(async () => first).mockReturnValueOnce(next.promise);
    render(<FinanceCaseList onCase={vi.fn()} />);
    await screen.findByRole('button', { name: 'CASE-001' });
    await waitFor(() => expect(search()).toBeEnabled());
    fireEvent.click(search());
    const old = row('CASE-001');
    if (!within(old).queryByText(staleText)) throw new Error('STALE_ROW_MARK_MISSING');
    expect(old).toHaveAccessibleDescription(staleText);
    expect(within(row('CASE-021')).getByText('NT$ 0')).toBeVisible();
    await act(async () => { next.resolve(result(['CASE-001'], 1, null)); });
    expect(row('CASE-001')).not.toHaveAccessibleDescription(staleText);
    expect(screen.queryByRole('button', { name: 'CASE-021' })).not.toBeInTheDocument();
  });

  it('renders the first page, appends automatically, preserves data on failure and retries', async () => {
    const first = result(['CASE-020'], 2, 'CASE-020');
    const last = result(['CASE-021'], 2, null);
    const pending = deferred<FinanceCaseListPage>();
    const read = query(first).mockResolvedValueOnce(first).mockReturnValueOnce(pending.promise)
      .mockResolvedValueOnce(first).mockResolvedValueOnce(last);
    render(<FinanceCaseList onCase={vi.fn()} />);
    await screen.findByRole('button', { name: 'CASE-020' });
    expect(search()).toBeEnabled();
    expect(screen.getByText(/已載入 1 \/ 2 案/)).toBeVisible();
    expect(screen.queryByRole('button', { name: 'CASE-021' })).not.toBeInTheDocument();
    await waitFor(() => expect(read.mock.calls[1]?.[0].after_case_no).toBe('CASE-020'));
    await act(async () => pending.reject(new Error('Read failed')));
    expect(await screen.findByRole('alert')).toBeVisible();
    expect(row('CASE-020')).toBeVisible();
    fireEvent.click(screen.getByRole('button', {name: '重試載入其餘資料'}));
    expect(row('CASE-020')).toBeVisible();
    await screen.findByRole('button', { name: 'CASE-021' });
    expect(row('CASE-020')).toBeVisible();
    expect(screen.queryByText(/已載入 2 \/ 2 案/)).not.toBeInTheDocument();
    expect(read.mock.calls[3]?.[0].after_case_no).toBe('CASE-020');
  });

  it('rejects a repeated cursor even when intermediate pages are empty', async () => {
    const read = query(result([], 2, 'A'))
      .mockResolvedValueOnce(result(['CASE-001'], 2, 'A'))
      .mockResolvedValueOnce(result([], 2, 'B'))
      .mockResolvedValueOnce(result([], 2, 'A'));
    render(<FinanceCaseList onCase={vi.fn()} />);
    expect(await screen.findByRole('alert')).toBeVisible();
    expect(read).toHaveBeenCalledTimes(3);
    expect(row('CASE-001')).toBeVisible();
    expect(screen.getByRole('button', {name:'重試載入其餘資料'})).toBeEnabled();
  });

  it('aborts background paging on a tab change and ignores a late response', async () => {
    const pending = deferred<FinanceCaseListPage>();
    const read = query(result(['NEW-TAB'], 1, null))
      .mockResolvedValueOnce(result(['OLD-1'], 2, 'OLD-1')).mockReturnValueOnce(pending.promise);
    const view = render(<FinanceCaseList onCase={vi.fn()} />);
    await screen.findByRole('button', { name: 'OLD-1' });
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    const signal = read.mock.calls[1][1]!;
    fireEvent.click(screen.getByRole('tab', {name: '所有案件'}));
    await screen.findByRole('button', {name: 'NEW-TAB'});
    expect(signal.aborted).toBe(true);
    await act(async () => pending.resolve(result(['OLD-2'], 2, null)));
    expect(screen.queryByRole('button', {name: 'OLD-2'})).not.toBeInTheDocument();
    view.unmount();
    expect(read.mock.lastCall?.[1]?.aborted).toBe(true);
  });

  it('shows accounting rows without querying retired reminder notices or showing send authority', async () => {
    const first = result(['CASE-001', 'CASE-021'], 2, null);
    query(first);
    const select = vi.fn();
    render(<FinanceCaseList onCase={select} />);
    await screen.findByRole('button', { name: 'CASE-001' });
    expect(within(row('CASE-001')).queryByRole('button', { name: '發出提醒' })).not.toBeInTheDocument();
    expect(within(row('CASE-021')).queryByRole('button', { name: '發出提醒' })).not.toBeInTheDocument();
    expect(within(row('CASE-021')).getByText(/^(訂金|第一期|第二期) · /)).toBeVisible();
    expect(select).not.toHaveBeenCalled();
  });
});
