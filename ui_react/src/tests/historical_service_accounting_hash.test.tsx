import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { sessionClient } from '../api/auth/session_client';

beforeEach(() => {
  sessionClient.setSession('historical-entry-session', {
    id: 7,
    username: 'historical-entry-admin',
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

describe('Historical service accounting page retirement', () => {
  it.each(['#historical-service-accounting', '#/historical-service-accounting'])(
    'opens the default workbench for retired hash %s',
    async (hash) => {
      window.history.replaceState(null, '', hash);
      render(<App />);

      expect(await screen.findByRole('heading', { name: '待辦看板' })).toBeVisible();
      expect(screen.getByRole('button', { name: '待辦看板', current: 'page' })).toBeVisible();
      expect(screen.queryByRole('heading', { name: '客戶名冊' })).not.toBeInTheDocument();
      expect(vi.mocked(fetch).mock.calls.some(([input]) =>
        String(input).includes('/historical-service-accounting'))).toBe(false);
    },
  );

  it('preserves the retained Data Browser alias to the client registry', async () => {
    window.history.replaceState(null, '', '#data-browser');
    render(<App />);

    expect(await screen.findByRole('heading', { name: '客戶名冊' })).toBeVisible();
    expect(screen.getByRole('button', { name: '客戶名冊', current: 'page' })).toBeVisible();
    expect(screen.queryByRole('heading', { name: '待辦看板' })).not.toBeInTheDocument();
  });
});
