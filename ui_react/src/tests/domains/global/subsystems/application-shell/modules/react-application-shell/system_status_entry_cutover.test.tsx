/**
 * File: system_status_entry_cutover.test.tsx
 * Description: 驗證系統狀態獨立入口已切除，同時保留既有 snapshot 查詢與右上角狀態指示。
 */
import { StrictMode } from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../../../../../../../App';
import { MasterLayout, NAV_ITEMS, PAGE_SECTION_MAP } from '../../../../../../../components/MasterLayout';
import {
  fetchPerformanceSnapshot,
  SYSTEM_STATUS_ENDPOINT,
} from '../../../../../../../api/system/system_status_client';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { notificationTasksClient } from '../../../../../../../api/line_notifications/notification_tasks_client';

const snapshotEnvelope = (overrides: Record<string, unknown> = {}) => ({
  success: true,
  message: 'Success',
  data: {
    started_at: '2026-08-20T01:02:03Z',
    request_count: 17,
    average_response_time_ms: 24.5,
    p50_response_time_upper_bound_ms: 20,
    p95_response_time_upper_bound_ms: 50,
    maximum_response_time_ms: 180,
    ...overrides,
  },
  error: null,
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function authenticate(): void {
  sessionClient.setSession('system-status-candidate-token', {
    id: 1,
    username: 'system-status-admin',
    display_name: '系統狀態驗證管理員',
    role: 'system_admin',
    capabilities: ['system.administration'],
    is_root: true,
    access_control_version: 1,
  });
}

describe('System Status entry cutover contract', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(notificationTasksClient,'pendingCount').mockResolvedValue(0);
    sessionClient.clearSession();
    act(() => {
      window.history.replaceState(null, '', '#');
    });
  });

  afterEach(() => {
    sessionClient.clearSession();
    act(() => {
      window.history.replaceState(null, '', '#');
    });
    vi.restoreAllMocks();
  });

  it('未認證時阻擋 #system-status 並不發起工作區查詢', () => {
    act(() => {
      window.history.replaceState(null, '', '#system-status');
    });
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    render(
      <StrictMode>
        <App />
      </StrictMode>
    );

    expect(screen.getByRole('heading', { name: '月子工會管理系統' })).toBeInTheDocument();
    expect(screen.queryByTestId('system-status.page')).not.toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('system-status 不再是 canonical page 或 audit navigation，shell 仍使用原 snapshot contract', async () => {
    authenticate();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse(snapshotEnvelope({ recent_error_count: 3, error_window_seconds: 300 }))
    );

    expect(PAGE_SECTION_MAP).not.toHaveProperty('system-status');
    expect(NAV_ITEMS).not.toEqual(
      expect.arrayContaining([expect.objectContaining({ id: 'system-status' })])
    );

    render(
      <MasterLayout
        currentSection="audit"
        currentPage="account-management"
        onSelectSection={() => undefined}
        onSelectPage={() => undefined}
        onLogout={() => undefined}
      />
    );

    expect(screen.queryByRole('button', { name: /系統狀態/ })).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId('system-status-indicator')).toHaveTextContent('系統在線'));
    expect(screen.getByTestId('system-status-indicator')).toHaveTextContent('近 5 分鐘有 3 筆 HTTP 錯誤。');
    expect(fetchSpy).toHaveBeenCalledOnce();
    expect(fetchSpy).toHaveBeenCalledWith(
      SYSTEM_STATUS_ENDPOINT,
      expect.objectContaining({ method: 'GET' })
    );
  });

  it('未登入 direct query 在 fetch 前以 typed error fail closed 且零網路請求', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch');

    await expect(fetchPerformanceSnapshot()).rejects.toMatchObject({
      name: 'ApiHttpError',
      status: 401,
      code: 'SYSTEM_STATUS_UNAUTHENTICATED',
    });
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('單次 snapshot Query 只發出一次 authenticated GET，不產生其他 HTTP method', async () => {
    authenticate();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse(snapshotEnvelope())
    );

    await expect(fetchPerformanceSnapshot()).resolves.toMatchObject({ request_count: 17 });

    expect(fetchSpy).toHaveBeenCalledOnce();
    expect(fetchSpy).toHaveBeenCalledWith(
      SYSTEM_STATUS_ENDPOINT,
      expect.objectContaining({
        method: 'GET',
        headers: expect.objectContaining({
          Authorization: 'Bearer system-status-candidate-token',
        }),
      })
    );
    expect(fetchSpy.mock.calls.every(([, options]) => options?.method === 'GET')).toBe(true);
  });

  it('caller 不能以大小寫變形 Authorization 覆蓋目前 session token', async () => {
    authenticate();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse(snapshotEnvelope())
    );

    await fetchPerformanceSnapshot({
      headers: {
        authorization: 'Bearer caller-controlled-token',
        'X-Candidate-Probe': 'preserved',
      },
      timeoutMs: 4321,
    });

    expect(fetchSpy).toHaveBeenCalledWith(
      SYSTEM_STATUS_ENDPOINT,
      expect.objectContaining({
        method: 'GET',
        headers: expect.objectContaining({
          Authorization: 'Bearer system-status-candidate-token',
          'X-Candidate-Probe': 'preserved',
        }),
      })
    );
    const requestHeaders = fetchSpy.mock.calls[0]?.[1]?.headers as Record<string, string>;
    expect(requestHeaders).not.toHaveProperty('authorization');
  });

  it('不同自訂 header 的 snapshot 不共用進行中的 GET', async () => {
    authenticate();
    let resolveDefault!: (response: Response) => void;
    const defaultResponse = new Promise<Response>((resolve) => {
      resolveDefault = resolve;
    });
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
      .mockReturnValueOnce(defaultResponse)
      .mockResolvedValueOnce(jsonResponse(snapshotEnvelope({ request_count: 9 })));

    const defaultQuery = fetchPerformanceSnapshot();
    const customQuery = fetchPerformanceSnapshot({ headers: { 'X-Candidate-Probe': 'separate' } });

    expect(fetchSpy).toHaveBeenCalledTimes(2);
    resolveDefault(jsonResponse(snapshotEnvelope({ request_count: 8 })));

    await expect(defaultQuery).resolves.toMatchObject({ request_count: 8 });
    await expect(customQuery).resolves.toMatchObject({ request_count: 9 });
  });

  it('帶 no-store 的 snapshot 不與預設 GET 共用請求', async () => {
    authenticate();
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse(snapshotEnvelope({ request_count: 8 })))
      .mockResolvedValueOnce(jsonResponse(snapshotEnvelope({ request_count: 9 })));

    await expect(Promise.all([
      fetchPerformanceSnapshot(),
      fetchPerformanceSnapshot({ cache: 'no-store' }),
    ])).resolves.toMatchObject([{ request_count: 8 }, { request_count: 9 }]);

    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(fetchSpy).toHaveBeenNthCalledWith(
      2, SYSTEM_STATUS_ENDPOINT, expect.objectContaining({ cache: 'no-store' })
    );
  });

  it('non-System page 的 Shell status query 在 StrictMode 下也只送一次 GET', async () => {
    authenticate();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse(snapshotEnvelope())
    );

    render(
      <StrictMode>
        <MasterLayout
          currentSection="operations"
          currentPage="order-workbench-v2"
          onSelectSection={() => undefined}
          onSelectPage={() => undefined}
          onLogout={() => undefined}
        />
      </StrictMode>
    );

    await waitFor(() => expect(screen.getByTestId('system-status-indicator')).toHaveTextContent('系統在線'));
    expect(fetchSpy).toHaveBeenCalledOnce();
    expect(fetchSpy).toHaveBeenCalledWith(
      SYSTEM_STATUS_ENDPOINT,
      expect.objectContaining({ method: 'GET' })
    );
  });
});
