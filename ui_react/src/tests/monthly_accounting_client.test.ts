/**
 * File: monthly_accounting_client.test.ts
 * Description: 驗證每月帳務與應收查詢皆傳入 60 秒逾時設定，避免跨月查詢提前中斷。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { sessionClient } from '../api/auth/session_client';
import { monthlyAccountingClient } from '../api/finance_import/monthly_accounting_client';
import { transport } from '../api/shared/transport';

describe('monthlyAccountingClient', () => {
  beforeEach(() => {
    sessionClient.setSession('finance-token', {
      id: 1,
      username: 'accountant',
      display_name: '會計',
      role: 'admin',
    });
  });

  afterEach(() => {
    sessionClient.clearSession();
    vi.restoreAllMocks();
  });

  it('passes timeoutMs: 60000 when querying monthly accounting across months', async () => {
    const controller = new AbortController();
    const getSpy = vi.spyOn(transport, 'get').mockResolvedValue({
      success: true,
      message: 'ok',
      data: {
        start_month: '2026-11',
        end_month: '2027-01',
        category: 'all',
        as_of: '2026-12-19',
        rows: [],
        excluded_cases: [],
        undated_item_count: 0,
        prior_overdue_receivable_count: 0,
        prior_overdue_receivable_ntd: 0,
        earliest_prior_overdue_month: null,
      },
      error: null,
    });

    const result = await monthlyAccountingClient.query(
      { start_month: '2026-11', end_month: '2027-01', category: 'all' },
      controller.signal,
    );

    expect(result.start_month).toBe('2026-11');
    expect(getSpy).toHaveBeenCalledWith(
      '/api/v1/finance-import/accounting/monthly',
      {
        token: 'finance-token',
        signal: controller.signal,
        params: { start_month: '2026-11', end_month: '2027-01', category: 'all' },
        timeoutMs: 60000,
      },
    );
  });

  it('passes timeoutMs: 60000 when querying receivables', async () => {
    const controller = new AbortController();
    const getSpy = vi.spyOn(transport, 'get').mockResolvedValue({
      success: true,
      message: 'ok',
      data: {
        due_month: '2026-12',
        category: 'subsidy',
        items: [],
        undated_count: 0,
      },
      error: null,
    });

    const result = await monthlyAccountingClient.receivables('2026-12', 'subsidy', false, controller.signal);

    expect(result.due_month).toBe('2026-12');
    expect(getSpy).toHaveBeenCalledWith(
      '/api/v1/finance-import/accounting/receivables',
      {
        token: 'finance-token',
        signal: controller.signal,
        params: { category: 'subsidy', undated_only: 'false', due_month: '2026-12' },
        timeoutMs: 60000,
      },
    );
  });
});
