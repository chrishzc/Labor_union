import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { sessionClient } from '../api/auth/session_client';

beforeEach(() => {
  sessionClient.setSession('line-retired-entry-session', {
    id: 7,
    username: 'line-retired-entry-admin',
    display_name: '測試管理員',
    role: 'system_admin',
    capabilities: ['system.administration'],
    is_root: true,
    access_control_version: 1,
  });
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(
    JSON.stringify({ success: true, data: { items: [], total: 0 } }),
    { status: 200, headers: { 'content-type': 'application/json' } },
  ));
});

afterEach(() => {
  cleanup();
  sessionClient.clearSession();
  window.history.replaceState(null, '', '#');
  vi.restoreAllMocks();
});

describe('Retired LINE runtime workspace', () => {
  it.each([
    ['line-management', '身分與授權'],
    ['line-notifications', '通知與發送'],
    ['line-interface', '圖文選單'],
  ])('keeps the normal scope fallback when %s is opened with tab=runtime', async (route, tabName) => {
    window.history.replaceState(null, '', `#${route}?tab=runtime`);
    render(<App />);

    await waitFor(() => {
      const tab = document.querySelector('[data-control-id^="line.tab."][aria-current="page"]');
      expect(tab).toBeVisible();
      expect(tab).toHaveTextContent(tabName);
    });
    expect(screen.queryByRole('heading', { name: 'LINE 安全狀態' })).not.toBeInTheDocument();
    expect(vi.mocked(fetch).mock.calls.some(([input]) =>
      String(input).includes('/api/v1/runtime/line-alert-targets'))).toBe(false);
  });

  it('preserves the compatibility redirect from the old overdue hash to finance', async () => {
    window.history.replaceState(null, '', '#line-management?tab=payment_overdue');
    render(<App />);

    expect(await screen.findByRole('heading', { name: '帳務中心' }, { timeout: 3000 })).toBeVisible();
    expect(screen.getByRole('button', { name: '案件帳務', current: 'page' })).toBeVisible();
    expect(window.location.hash).toBe('#finance?tab=receipts&view=overdue');
  });
});
