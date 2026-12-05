/**
 * File: reports_entry_cross_owner_cutover.test.tsx
 * Description: 驗證 #reports 的營運週報三分頁、季度／年度 regression 與跨 owner GET 邊界。
 */
import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { sessionClient } from '../api/auth/session_client';
import { notifyCaseAccountingChanged } from '../api/shared/case_accounting_changes';
import type { SubsidyReportPreview } from '../api/reports/subsidy_report_query_schemas';
import { SUBSIDY_REPORT_RESPONSE } from './fixtures/reports/subsidy_report_query_contract_fixtures';
import { WEEKLY_OPERATIONS_REPORT } from './fixtures/reports/weekly_operations_report_contract_fixtures';

const QUARTERLY_ENDPOINT = '/api/v1/finance-reports/subsidy-reconciliation/quarterly';
const ANNUAL_ENDPOINT = '/api/v1/finance-reports/subsidy-reconciliation/annual';
const WEEKLY_ENDPOINT = '/api/v1/operations-reports/weekly';
const CASE_STATISTICS_ENDPOINT = '/api/v1/operations-reports/case-statistics';
const SYSTEM_STATUS_ENDPOINT = '/api/v1/system/status/performance-snapshot';
const APP_SHELL_NOTIFICATION_CATALOG_ENDPOINT = '/api/v1/line/notification-tasks';

type FetchRecord = {
  path: string;
  method: string;
  search: string;
};

type FetchStubOptions = {
  reportResponse?: (kind: 'quarterly' | 'annual', year: number, quarter: number | null, call: number) => Response;
  weeklyResponse?: (startDate: string, endDate: string, call: number) => Response;
};

function requestUrl(input: string | URL | Request): URL {
  const raw = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
  return new URL(raw, 'http://admin.test');
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function reportEnvelope(
  kind: 'quarterly' | 'annual',
  year: number,
  quarter: number | null,
  data: SubsidyReportPreview = SUBSIDY_REPORT_RESPONSE.data,
): unknown {
  return {
    success: true,
    message: '成功取得補助報表',
    data: {
      ...data,
      period_kind: kind,
      application_year: year,
      quarter,
    },
    error: null,
  };
}

function weeklyEnvelope(startDate: string, endDate: string, data = WEEKLY_OPERATIONS_REPORT): unknown {
  return {
    success: true,
    message: '成功取得營運週報',
    data: {
      ...data,
      period: { ...data.period, start_date: startDate, end_date: endDate, period_label: `${startDate}～${endDate}` },
      service_rows: data.service_rows.map((row) => ({ ...row, period_start_date: startDate, period_end_date: endDate })),
    },
    error: null,
  };
}

function systemStatusEnvelope(): unknown {
  return {
    success: true,
    message: '成功取得系統效能快照',
    data: {
      started_at: '2026-08-20T01:02:03Z',
      request_count: 17,
      average_response_time_ms: 24.5,
      p50_response_time_upper_bound_ms: 20,
      p95_response_time_upper_bound_ms: 50,
      maximum_response_time_ms: 180,
    },
    error: null,
  };
}

function typedUnavailableResponse(): unknown {
  return {
    detail: {
      error: {
        category: 'unavailable',
        code: 'SUBSIDY_REPORT_UNAVAILABLE',
        message: '補助報表服務暫時無法使用',
        field_errors: [],
        domain_blockers: [],
        retryable: true,
        correlation_id: 'reports-entry-cross-owner-cutover',
        current_version: null,
      },
    },
  };
}

function emptyWeeklyData() {
  return {
    ...WEEKLY_OPERATIONS_REPORT,
    summary: {
      ...WEEKLY_OPERATIONS_REPORT.summary,
      application_count: 0,
      general_eligible_count: 0,
      subsidized_eligible_count: 0,
      rejection_unpartitioned_count: 0,
      order_established_count: 0,
      incomplete_count: 0,
    },
    case_rows: [],
    service_rows: [],
    subsidy_partitions: WEEKLY_OPERATIONS_REPORT.subsidy_partitions.map((partition) => ({
      ...partition,
      row_count: 0,
      total_amount_ntd: 0,
      rows: [],
    })),
  };
}

function installFetchStub(options: FetchStubOptions = {}): FetchRecord[] {
  const requests: FetchRecord[] = [];
  let reportCalls = 0;
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = requestUrl(input);
    const path = url.pathname;
    const request = {
      path,
      method: (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase(),
      search: url.search,
    };
    requests.push(request);

    if (isAppShellNotificationCatalogRequest(request)) {
      return jsonResponse({ success: true, message: 'ok', data: [], error: null });
    }

    if (path === '/api/v1/staff/summaries') return jsonResponse({success:true,message:'ok',data:{items:[],next_cursor:null},error:null});
    if (path === SYSTEM_STATUS_ENDPOINT) return jsonResponse(systemStatusEnvelope());
    if (path === CASE_STATISTICS_ENDPOINT) return jsonResponse({
      success: true, message: 'ok', error: null, data: {
        case_category: 'non_citizen', year: Number(url.searchParams.get('year')), quarter: null, month: null,
        start_date: `${url.searchParams.get('year')}-01-01`, end_date: `${url.searchParams.get('year')}-12-31`,
        timezone: 'Asia/Taipei', available_years: [Number(url.searchParams.get('year'))], annual_application_count: 0,
        generated_at: '2026-11-03T00:00:00+08:00', summary: {
          application_count: 0, general_eligible_count: 0, general_ineligible_count: 0,
          subsidized_eligible_count: 0, subsidized_ineligible_count: 0,
          order_established_count: 0, negotiating_count: 0, cancelled_count: 0, review_rejected_count: 0,
          order_status_counts: { 待補件: 0, 洽談中: 0, 訂單成立: 0, 服務中: 0, 訂單完成: 0, 訂單取消: 0 },
          unclassified_qualification_count: 0, other_status_count: 0,
        },
      },
    });
    if (path === WEEKLY_ENDPOINT) {
      reportCalls += 1;
      const startDate = url.searchParams.get('start_date') ?? '';
      const endDate = url.searchParams.get('end_date') ?? '';
      return options.weeklyResponse?.(startDate, endDate, reportCalls) ?? jsonResponse(weeklyEnvelope(startDate, endDate));
    }
    if (path !== QUARTERLY_ENDPOINT && path !== ANNUAL_ENDPOINT) {
      throw new Error(`Unexpected API path: ${path}`);
    }

    reportCalls += 1;
    const kind = path === QUARTERLY_ENDPOINT ? 'quarterly' : 'annual';
    const year = Number(url.searchParams.get('application_year'));
    const quarterValue = url.searchParams.get('quarter');
    const quarter = quarterValue === null ? null : Number(quarterValue);
    return options.reportResponse?.(kind, year, quarter, reportCalls)
      ?? jsonResponse(reportEnvelope(kind, year, quarter));
  });
  return requests;
}

let authNonce = 0;

function authenticate(): void {
  authNonce += 1;
  sessionClient.setSession(`reports-entry-cross-owner-token-${authNonce}`, {
    id: 7,
    username: 'reports-entry-admin',
    display_name: 'Reports 入口驗證管理員',
    role: 'system_admin',
    capabilities: ['system.administration'],
    is_root: true,
    access_control_version: 1,
  });
}

function setReportsHash(): void {
  act(() => window.history.replaceState(null, '', '#reports'));
}

function isAppShellNotificationCatalogRequest({ path, method, search }: FetchRecord): boolean {
  return path === APP_SHELL_NOTIFICATION_CATALOG_ENDPOINT && method === 'GET' && search === '';
}

function countPath(requests: readonly FetchRecord[], path: string): number {
  return requests.filter((request) => request.path === path).length;
}

describe('Reports #reports cross-owner entry static subgate', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    sessionClient.clearSession();
    setReportsHash();
  });

  afterEach(() => {
    cleanup();
    sessionClient.clearSession();
    act(() => window.history.replaceState(null, '', '#'));
    vi.restoreAllMocks();
  });

  it('actual StrictMode #reports only links to the accounting subsidy entry with existing GET boundaries', async () => {
    authenticate();
    const requests = installFetchStub();

    render(
      <StrictMode>
        <App />
      </StrictMode>,
    );

    await waitFor(() => expect(screen.getByRole('table', { name: '週報案件受理總表' })).toBeInTheDocument());
    expect(window.location.hash).toBe('#reports');
    expect(screen.getByText('📊 工會營運報表')).toBeInTheDocument();
    expect(screen.queryByText('🩺 系統狀態')).not.toBeInTheDocument();
    expect(document.querySelector('[data-surface-id="system-status.page"]')).toBeNull();

    expect(countPath(requests, WEEKLY_ENDPOINT)).toBe(1);
    expect(screen.getAllByRole('tab')).toHaveLength(2);
    expect(document.querySelector('[data-control-id="reports.export.full-workbook"]')).toBeEnabled();
    expect(screen.queryByRole('tab', {name:'補助案件統計表'})).not.toBeInTheDocument();
    const link=screen.getByRole('link',{name:'前往政府補助清單 →'});
    expect(link).toHaveAttribute('href','#finance?tab=government-list');
    act(() => {
      window.history.replaceState(null, '', '#finance?tab=government-list');
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });
    await act(async () => {
      await vi.dynamicImportSettled();
    });
    await screen.findByRole('table',{name:'一般市民補助案件統計明細'});
    expect(window.location.hash).toBe('#finance?tab=government-list');
    // The subsidy workspace opens its own weekly report after navigation.
    expect(countPath(requests, WEEKLY_ENDPOINT)).toBe(2);
    expect(screen.getAllByText(/NT\$ 12,000/).length).toBeGreaterThan(0);
    expect(screen.getByRole('table', { name: '一般市民補助案件統計明細' })).toBeInTheDocument();
    expect(screen.getByText('(114)一般市民')).toBeInTheDocument();
    expect(screen.getByText('2026年第三季')).toBeInTheDocument();
    expect(screen.queryByText(/A\*+/)).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '原住民' })).toBeInTheDocument();
    expect(screen.getAllByText('此類別目前沒有資料。')).toHaveLength(2);

    fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'quarterly' } });
    await waitFor(() => expect(screen.getByText('CASE-RPT-001')).toBeInTheDocument());
    expect(document.querySelector('[data-control-id="reports.export.quarterly-xlsx"]')).toBeEnabled();

    fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'annual' } });
    await waitFor(() => expect(screen.getByText(/2026 年度/)).toBeInTheDocument());
    expect(countPath(requests, ANNUAL_ENDPOINT)).toBe(1);
    expect(document.querySelector('[data-control-id="reports.export.annual-xlsx"]')).toBeEnabled();
    expect(screen.queryByText(/未開放|後端尚未提供/)).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'quarterly' } });
    await screen.findByRole('table', { name: '一般市民季度補助明細' });
    await act(async () => {
      fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'annual' } });
    });
    expect(screen.getByRole('table', { name: '一般市民年度補助明細' })).toBeInTheDocument();
    expect(countPath(requests, ANNUAL_ENDPOINT)).toBe(1);

    fireEvent.click(screen.getByRole('button', { name: '重新載入' }));
    await waitFor(() => expect(countPath(requests, ANNUAL_ENDPOINT)).toBe(2));
    await screen.findByRole('table', { name: '一般市民年度補助明細' });

    fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'quarterly' } });
    await screen.findByRole('table', { name: '一般市民季度補助明細' });
    act(() => notifyCaseAccountingChanged('CASE-RPT-001'));
    fireEvent.change(screen.getByLabelText('報表範圍'), { target: { value: 'annual' } });
    await waitFor(() => expect(countPath(requests, ANNUAL_ENDPOINT)).toBe(3));
    await screen.findByRole('table', { name: '一般市民年度補助明細' });
    expect(requests.filter((request) => request.path === ANNUAL_ENDPOINT).every(
      ({search}) => new URLSearchParams(search).get('application_year') === '2026',
    )).toBe(true);

    // Neither the quarterly nor the annual view should fetch another weekly report.
    expect(countPath(requests, WEEKLY_ENDPOINT)).toBe(2);
    expect(countPath(requests, QUARTERLY_ENDPOINT)).toBeGreaterThanOrEqual(2);
    expect(requests.every((request) => request.method === 'GET')).toBe(true);
    // The authenticated shell reads its badge catalog independently of the current page.
    expect(requests.filter((request) => !isAppShellNotificationCatalogRequest(request) && ![
      '/api/v1/staff/summaries',
      QUARTERLY_ENDPOINT,
      ANNUAL_ENDPOINT,
      WEEKLY_ENDPOINT,
      CASE_STATISTICS_ENDPOINT,
      SYSTEM_STATUS_ENDPOINT,
    ].includes(request.path))).toEqual([]);
  });

  it('無案件時維持明確空狀態，但仍可管理查詢期間涵蓋的週指標', async () => {
    authenticate();
    const emptyRequests = installFetchStub({
      weeklyResponse: (startDate, endDate) => jsonResponse(weeklyEnvelope(startDate, endDate, emptyWeeklyData())),
    });

    render(
      <StrictMode>
        <App />
      </StrictMode>,
    );

    await waitFor(() => expect(screen.getByText('此期間沒有案件受理資料。')).toBeInTheDocument());
    expect(screen.getByRole('heading', { name: '每週推廣與詢問數值' })).toBeInTheDocument();
    expect(screen.queryByText('王**')).not.toBeInTheDocument();
    expect(countPath(emptyRequests, WEEKLY_ENDPOINT)).toBe(1);
    expect(emptyRequests.every((request) => request.method === 'GET')).toBe(true);
  });

  it('typed unavailable fail closed；人工retry最多只增加一次同scope GET', async () => {
    authenticate();
    let retryRequested = false;
    const unavailableRequests = installFetchStub({
      weeklyResponse: (startDate, endDate) => retryRequested
        ? jsonResponse(weeklyEnvelope(startDate, endDate))
        : jsonResponse(typedUnavailableResponse(), 503),
    });

    render(
      <StrictMode>
        <App />
      </StrictMode>,
    );

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('補助報表服務暫時無法使用'));
    expect(countPath(unavailableRequests, WEEKLY_ENDPOINT)).toBe(1);
    retryRequested = true;
    fireEvent.click(screen.getByRole('button', { name: '重試' }));
    await waitFor(() => expect(screen.getByRole('table', { name: '週報案件受理總表' })).toBeInTheDocument());
    expect(countPath(unavailableRequests, WEEKLY_ENDPOINT)).toBe(2);
    expect(unavailableRequests.every((request) => request.method === 'GET')).toBe(true);
  });
});
