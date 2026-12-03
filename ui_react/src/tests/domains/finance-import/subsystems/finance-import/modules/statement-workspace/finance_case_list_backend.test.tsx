import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { financeAccountingClient, type FinanceCaseListPage } from '../../../../../../../api/finance_import/finance_accounting_client';
import { paymentOverdueReminderClient } from '../../../../../../../api/line_order_groups/payment_overdue_reminder_client';
import { FinanceCaseList } from '../../../../../../../components/FinanceCaseList';

function result(caseNos: string[], total: number, next: string | null, failures = 0): FinanceCaseListPage {
  return {
    total_count: total, next_cursor: next, unknown_timeline_count: 0, unresolved_accounting_count: failures,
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

describe('original finance case list with the backend page', () => {
  it('filters at the server and shows case 21 without fetching individual accounting', async () => {
    const keys = Array.from({ length: 21 }, (_, index) => `CASE-${String(index + 1).padStart(3, '0')}`);
    const readPage = vi.spyOn(financeAccountingClient, 'queryCaseList').mockImplementation(async query => {
      if (query.query_text === 'CASE-021') return result(keys.slice(-1), 1, null);
      return query.after_case_no ? result(keys.slice(-1), 21, null) : result(keys.slice(0, 20), 21, keys[19]);
    });
    const singleCase = vi.spyOn(financeAccountingClient, 'query');
    const reminders = vi.spyOn(paymentOverdueReminderClient, 'cases').mockResolvedValue([]);
    render(<FinanceCaseList onCase={vi.fn()}/>);
    await screen.findByRole('button', { name: 'CASE-020' });
    expect(screen.queryByRole('button', { name: 'CASE-021' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
    const last = await screen.findByRole('button', { name: 'CASE-021' });
    const row = last.closest('tr');
    if (!row) throw new Error('case 21 is missing');
    expect(within(row).getByText('NT$ 0')).toBeVisible();
    expect(readPage).toHaveBeenLastCalledWith(expect.objectContaining({ after_case_no: 'CASE-020', page_size: 20 }), expect.any(AbortSignal));
    expect(reminders).toHaveBeenLastCalledWith(['CASE-021'], expect.any(AbortSignal));

    fireEvent.change(screen.getByPlaceholderText('案件編號、客戶或月嫂'), { target: { value: 'CASE-021' } });
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await screen.findByText(/搜尋範圍共 1 案/);
    expect(readPage).toHaveBeenLastCalledWith(expect.objectContaining({ query_text: 'CASE-021' }), expect.any(AbortSignal));
    expect(singleCase).not.toHaveBeenCalled();
  });

  it('distinguishes a failed eligibility read from a complete zero', async () => {
    vi.spyOn(financeAccountingClient, 'queryCaseList')
      .mockResolvedValueOnce(result([], 0, null, 1))
      .mockResolvedValueOnce(result([], 0, null));
    render(<FinanceCaseList onCase={vi.fn()}/>);
    await screen.findByText(/有 1 案期別待確認/);
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    expect(await screen.findByText('目前沒有符合條件的進行中案件。')).toBeVisible();
  });
});
