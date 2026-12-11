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

  it('retains a final-page cursor on failure, and falls back only after a complete empty page', async () => {
    const ids = Array.from({length: 20}, (_, i) => 'CASE-' + String(i + 1).padStart(3, '0'));
    const first = result(ids, 21, 'CASE-020');
    const last = result(['CASE-021'], 21, null);
    const read = query(first).mockResolvedValueOnce(first).mockResolvedValueOnce(last)
      .mockRejectedValueOnce(new Error('Read failed')).mockResolvedValueOnce(last)
      .mockResolvedValueOnce(result([], 20, null))
      .mockResolvedValueOnce(result(ids, 20, null));
    render(<FinanceCaseList onCase={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole('button', { name: '下一頁' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
    await screen.findByRole('button', { name: 'CASE-021' });
    await waitFor(() => expect(search()).toBeEnabled());
    fireEvent.click(search());
    expect(await screen.findByRole('alert')).toBeVisible();
    fireEvent.click(search());
    await screen.findByRole('button', { name: 'CASE-021' });
    await waitFor(() => expect(search()).toBeEnabled());
    expect(read.mock.calls[3]?.[0].after_case_no).toBe('CASE-020');
    fireEvent.click(search());
    expect(await screen.findByRole('button', { name: 'CASE-020' })).toBeVisible();
    expect(read.mock.lastCall?.[0].after_case_no).toBeUndefined();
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
