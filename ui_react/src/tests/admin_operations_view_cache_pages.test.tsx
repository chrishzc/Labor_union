import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useEffect, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AdminOperationsViewProvider, useAdminOperationsViews } from '../pages/admin_operations_view_cache';
import { FinanceCaseList } from '../components/FinanceCaseList';
import { NotificationTasksPage } from '../pages/NotificationTasksPreviewPage';
import { financeAccountingClient, type FinanceCaseListPage } from '../api/finance_import/finance_accounting_client';
import { notificationTasksClient } from '../api/line_notifications/notification_tasks_client';
import { notifyCaseAccountingChanged, subscribeCaseAccountingChanges } from '../api/shared/case_accounting_changes';
import { ADMIN_SESSION_UNAUTHORIZED_EVENT, transport } from '../api/shared/transport';
import { FinancePage } from '../pages/FinancePage';
import { sessionClient } from '../api/auth/session_client';
import { UnsavedChangesProvider } from '../components/UnsavedChanges';

const sampleCaseListPage: FinanceCaseListPage = {
  items: [
    {
      order: {
        case_no: 'CASE-CACHE-001',
        client_name: '快取測試客戶',
        order_status: '訂單成立',
        identity_status: '一般市民',
        service_days: 10,
        start_date: '2026-12-01',
        end_date: '2026-12-10',
        actual_start_date: '2026-12-01',
        actual_end_date: '2026-12-10',
        staff_name: '月嫂甲',
        total_employer_self_pay_payable: 24000,
      },
      accounting: {
        case_total_ntd: 36000,
        collection_progress: {
          stage: 'first',
          sources_complete: true,
          expected_ntd: 20000,
          received_ntd: 0,
          remaining_ntd: 20000,
          due_date: '2026-12-01',
        },
        ongoing_completed: false,
        accounting_pending_reasons: [],
        scheme_pending_reason: null,
        has_formal_obligations: true,
        historical_stages: false,
        full_subsidy: false,
        estimate_stage: null,
      },
      accounting_read_failed: false,
      client_line_bound: true,
      client_line_name: 'LINE客戶',
    },
  ],
  total_count: 1,
  next_cursor: null,
  unknown_timeline_count: 0,
  unresolved_accounting_count: 0, unresolved_accounting_case_nos: [],
};

describe('AdminOperationsViewProvider cache & SWR behavior', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    window.location.hash = '#finance';
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('runs the shared finance refresh command once and re-queries the current list after commit', async () => {
    const read = vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(sampleCaseListPage);
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('test-finance-session');
    const post = vi.spyOn(transport, 'post').mockImplementation(async () => {
      await new Promise<void>(resolve => { release = resolve; });
      return { success: true, message: 'OK', data: {
        scanned_open_cases: 3, scanned_cases: 3, skipped_root_or_settled_cases: 1, as_of: "2026-11-01T00:00:00Z", updated_cases: 1, skipped_root_settled_cases: 1,
        updated_order_due_dates: 1, updated_staff_obligations: 1, updated_installments: 0,
        updated_refunds: 0, failed_cases: 0, rebalanced_installments: 0, synced_projections: 0, blocked_settlement_cases: [],
      } };
    });
    let release: () => void = () => undefined;
    render(<UnsavedChangesProvider><AdminOperationsViewProvider><FinancePage /></AdminOperationsViewProvider></UnsavedChangesProvider>);
    await screen.findByText('CASE-CACHE-001');
    const refresh = screen.getByRole('button', { name: /重新整理未結清帳務/ });
    fireEvent.click(refresh);
    fireEvent.click(refresh);
    expect(refresh).toBeDisabled();
    expect(post).toHaveBeenCalledExactlyOnceWith(
      '/api/v1/finance/accounting/refresh-open', undefined, expect.objectContaining({ token: 'test-finance-session' }),
    );
    expect(read).toHaveBeenCalledTimes(1);
    await act(async () => release());
    const notice = await screen.findByText('已掃描 3 筆，更新 1 筆（略過 1 筆 Root 核銷或已結清）。');
    expect(notice).toHaveAttribute('role', 'status');
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    post.mockRejectedValueOnce(new Error('connection lost'));
    fireEvent.click(refresh);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('無法確認帳務整理是否完成');
    expect(alert).toHaveTextContent('畫面上的現有資料仍保留');
    expect(alert).not.toHaveTextContent('connection lost');
    expect(screen.queryByText(/已掃描/)).not.toBeInTheDocument();
    expect(screen.getByText('CASE-CACHE-001')).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(2);
    expect(post).toHaveBeenCalledTimes(2);
  });

  it('reuses 30s FinanceCaseList cache across remount, invalidates on case accounting change, and resets on 401', async () => {
    const querySpy = vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(sampleCaseListPage);

    function Harness({ showList }: { showList: boolean }) {
      const views = useAdminOperationsViews();
      const [revision, setRevision] = useState(0);
      useEffect(() => subscribeCaseAccountingChanges(() => {
        views.invalidateFinance();
        setRevision(v => v + 1);
      }), [views]);
      return (
        <div>
          <span data-testid="cache-has-entry">{String(Boolean(views.finance.caseList.read(JSON.stringify(['', 'ongoing', 'all', 'all', null]))))}</span>
          {showList && <FinanceCaseList revision={revision} onCase={() => {}} />}
        </div>
      );
    }

    const view = render(
      <UnsavedChangesProvider>
        <AdminOperationsViewProvider>
          <Harness showList />
        </AdminOperationsViewProvider>
      </UnsavedChangesProvider>,
    );

    await screen.findByText('CASE-CACHE-001');
    expect(querySpy).toHaveBeenCalledTimes(1);

    // Unmount and remount FinanceCaseList within 30s -> cache hit, no extra API call
    view.rerender(
      <UnsavedChangesProvider>
        <AdminOperationsViewProvider>
          <Harness showList={false} />
        </AdminOperationsViewProvider>
      </UnsavedChangesProvider>,
    );
    view.rerender(
      <UnsavedChangesProvider>
        <AdminOperationsViewProvider>
          <Harness showList />
        </AdminOperationsViewProvider>
      </UnsavedChangesProvider>,
    );
    expect(screen.getByText('CASE-CACHE-001')).toBeInTheDocument();
    expect(querySpy).toHaveBeenCalledTimes(1);

    // Accounting mutation invalidates cache -> refetches
    act(() => {
      notifyCaseAccountingChanged('CASE-CACHE-001');
    });
    await waitFor(() => expect(querySpy).toHaveBeenCalledTimes(2));

    // 401 unauthorized event resets entire AdminOperationsViews instance
    act(() => {
      window.dispatchEvent(new CustomEvent(ADMIN_SESSION_UNAUTHORIZED_EVENT, { detail: { rejectedToken: 'expired' } }));
    });
    await waitFor(() => expect(querySpy).toHaveBeenCalledTimes(3));
  });

  it('preserves finance subtab filters and loaded rows across remount, while explicit subtab resets query', async () => {
    const pageFor = (caseNo: string, nextCursor: string | null): FinanceCaseListPage => {
      const item = sampleCaseListPage.items[0];
      if (!item) throw new Error('sample case missing');
      return {
        ...sampleCaseListPage,
        total_count: 21,
        next_cursor: nextCursor,
        items: [{ ...item, order: { ...item.order, case_no: caseNo } }],
      };
    };
    const querySpy = vi.spyOn(financeAccountingClient, 'queryCaseList').mockImplementation(async request => {
      if (request.sub_tab === 'ongoing') return pageFor('CASE-CACHE-009', null);
      if (request.after_case_no === 'CASE-CACHE-001') return pageFor('CASE-CACHE-002', null);
      return pageFor('CASE-CACHE-001', 'CASE-CACHE-001');
    });

    function Harness({ showList, initialSubTab }: { showList: boolean; initialSubTab?: 'ongoing' | 'all' }) {
      return showList ? <FinanceCaseList initialSubTab={initialSubTab} onCase={() => {}} /> : <div>銀行對帳</div>;
    }

    const renderHarness = (showList: boolean, initialSubTab?: 'ongoing' | 'all') => (
      <UnsavedChangesProvider>
        <AdminOperationsViewProvider>
          <Harness showList={showList} initialSubTab={initialSubTab} />
        </AdminOperationsViewProvider>
      </UnsavedChangesProvider>
    );

    const view = render(renderHarness(true));
    await screen.findByText('CASE-CACHE-009');
    expect(querySpy).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('tab', { name: '所有案件' }));
    await screen.findByText('CASE-CACHE-002');
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'first' } });
    await waitFor(() => expect(querySpy).toHaveBeenCalledTimes(5));
    fireEvent.change(screen.getByLabelText('時效篩選'), { target: { value: 'action' } });
    await waitFor(() => expect(querySpy).toHaveBeenCalledTimes(7));
    await screen.findByText('CASE-CACHE-002');
    expect(querySpy).toHaveBeenCalledTimes(7);

    view.rerender(renderHarness(false));
    view.rerender(renderHarness(true));
    expect(screen.getByText('CASE-CACHE-002')).toBeInTheDocument();
    expect(querySpy).toHaveBeenCalledTimes(7);
    expect(screen.getByRole('tab', { name: '所有案件' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByLabelText('目前階段')).toHaveValue('first');
    expect(screen.getByLabelText('時效篩選')).toHaveValue('action');
    expect(screen.getByText('CASE-CACHE-001')).toBeInTheDocument();

    view.rerender(renderHarness(false));
    view.rerender(renderHarness(true, 'ongoing'));
    await screen.findByText('CASE-CACHE-009');
    expect(querySpy).toHaveBeenCalledTimes(8);
    expect(querySpy.mock.calls[7]?.[0]).toMatchObject({ sub_tab: 'ongoing', stage: 'first', timing: 'action' });
    expect(querySpy.mock.calls[7]?.[0]).not.toHaveProperty('after_case_no');

    view.rerender(renderHarness(false));
    view.rerender(renderHarness(true, 'all'));
    expect(screen.getByText('CASE-CACHE-001')).toBeInTheDocument();
    expect(screen.getByText('CASE-CACHE-002')).toBeInTheDocument();
    expect(querySpy).toHaveBeenCalledTimes(8);
  });

  it('keeps twenty finance case-list pages before evicting the oldest', () => {
    let captured: ReturnType<typeof useAdminOperationsViews> | undefined;
    function Probe() {
      captured = useAdminOperationsViews();
      return null;
    }

    render(
      <AdminOperationsViewProvider>
        <Probe />
      </AdminOperationsViewProvider>,
    );

    if (!captured) throw new Error('views not captured');
    const cache = captured.finance.caseList;
    for (let page = 1; page <= 20; page += 1) {
      expect(cache.write(`page-${page}`, sampleCaseListPage, cache.revision)).toBeDefined();
    }
    expect(cache.read('page-1')).toBeDefined();
    expect(cache.write('page-21', sampleCaseListPage, cache.revision)).toBeDefined();
    expect(cache.read('page-1')).toBeUndefined();
    expect(cache.read('page-2')).toBeDefined();
    expect(cache.read('page-21')).toBeDefined();
  });

  it('keeps fresh notifications on focus or same-scope remount, then revalidates stale snapshots', async () => {
    window.location.hash = '#notifications';
    const catalogSpy = vi.spyOn(notificationTasksClient, 'catalog').mockResolvedValue([
      {
        source: 'deposit',
        label: '訂金待通知',
        category_id: 'payments',
        category_label: '款項與群組',
        group: 'reminder',
      },
    ]);
    const listSpy = vi.spyOn(notificationTasksClient, 'list').mockResolvedValue({
      items: [
        {
          id: 'dep-1',
          source: 'deposit',
          group: 'reminder',
          title: '待繳訂金通知',
          summary: 'CASE-NOTIF-001',
          case_no: 'CASE-NOTIF-001',
          person: '測試客戶',
          reason: '待繳訂金',
          time: '2026-12-03T10:00:00+08:00',
          tag: '待通知',
          reference_id: null,
          recipient: null,
          message: null,
          unavailable_reason: null,
          expected_version: null,
          delivery_status: null,
          payment: null,
          log: null,
        },
      ],
      total: 1,
      next_cursor: null,
    });

    const view = render(
      <UnsavedChangesProvider>
        <AdminOperationsViewProvider>
          <NotificationTasksPage />
        </AdminOperationsViewProvider>
      </UnsavedChangesProvider>,
    );

    await screen.findAllByText('CASE-NOTIF-001');
    const initialCatalogCalls = catalogSpy.mock.calls.length;
    const initialListCalls = listSpy.mock.calls.length;
    expect(initialCatalogCalls).toBeGreaterThanOrEqual(1);
    expect(initialListCalls).toBeGreaterThanOrEqual(1);

    // Fresh focus does not refetch or blank the existing list.
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(catalogSpy.mock.calls.length).toBe(initialCatalogCalls);
    expect(listSpy.mock.calls.length).toBe(initialListCalls);
    expect(screen.getAllByText('CASE-NOTIF-001').length).toBeGreaterThan(0);

    // Returning to the page under the same provider retains the fresh snapshot.
    view.rerender(<UnsavedChangesProvider><AdminOperationsViewProvider>{null}</AdminOperationsViewProvider></UnsavedChangesProvider>);
    view.rerender(<UnsavedChangesProvider><AdminOperationsViewProvider><NotificationTasksPage /></AdminOperationsViewProvider></UnsavedChangesProvider>);
    expect(screen.getAllByText('CASE-NOTIF-001').length).toBeGreaterThan(0);
    expect(catalogSpy.mock.calls.length).toBe(initialCatalogCalls);
    expect(listSpy.mock.calls.length).toBe(initialListCalls);

    // After the freshness window, focus silently revalidates without clearing the list.
    const afterExpiry = Date.now() + 31_000;
    const now = vi.spyOn(Date, 'now').mockReturnValue(afterExpiry);
    try {
      act(() => { window.dispatchEvent(new Event('focus')); });
      expect(screen.getAllByText('CASE-NOTIF-001').length).toBeGreaterThan(0);
      await waitFor(() => expect(catalogSpy.mock.calls.length).toBeGreaterThan(initialCatalogCalls));
      await waitFor(() => expect(listSpy.mock.calls.length).toBeGreaterThan(initialListCalls));
    } finally { now.mockRestore(); }
  });
});
