/**
 * File: route_guard.test.tsx
 * Description: 驗證認證守衛、URL Hash 與帶 query 的 bounded deep-link 路由。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { App } from '../../../../../../../App';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { ADMIN_SESSION_UNAUTHORIZED_EVENT } from '../../../../../../../api/shared/transport';

describe('Route Guard & Shell Hash Navigation', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.restoreAllMocks();
    sessionClient.clearSession();
    window.history.replaceState(null, '', window.location.pathname + window.location.search);

    globalThis.fetch = vi.fn().mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === 'string' ? url : url.toString();

      if (urlStr.includes('/api/v1/admin/auth/login/challenges') && urlStr.includes('/verify')) {
        return {
          ok: true,
          status: 200,
          headers: new Headers({ 'content-type': 'application/json' }),
          json: async () => ({
            success: true,
            message: '登入成功',
            data: {
              access_token: 'bearer-guard-access-token',
              token_type: 'bearer',
              expires_at: '2099-12-31T23:59:59Z',
              admin: {
                id: 1,
                username: 'admin',
                display_name: '系統管理員',
                role: 'system_admin',
                capabilities: ['system.administration'],
                is_root: true,
                access_control_version: 1,
              },
            },
            error: null,
          }),
        };
      }

      if (urlStr.includes('/api/v1/admin/auth/login/challenges')) {
        return {
          ok: true,
          status: 200,
          headers: new Headers({ 'content-type': 'application/json' }),
          json: async () => ({
            success: true,
            message: '請輸入驗證器代碼',
            data: {
              challenge_id: 'ch-guard-test-12345',
              challenge_token: 'tok-guard-test-32chars-minimum-abcdef123456',
              challenge_type: 'factor_verification',
              expires_at: '2099-12-31T23:59:59Z',
            },
            error: null,
          }),
        };
      }

      if (urlStr.includes('/api/v1/admin/auth/logout')) {
        return {
          ok: true,
          status: 200,
          headers: new Headers({ 'content-type': 'application/json' }),
          json: async () => ({
            success: true,
            message: '已成功登出',
            data: { logged_out: true },
            error: null,
          }),
        };
      }

      // Default telemetry/metrics endpoint
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'application/json' }),
        json: async () => ({
          success: true,
          data: {
            started_at: '2026-08-09T00:00:00Z',
            request_count: 10,
            average_response_time_ms: 15.0,
            p50_response_time_upper_bound_ms: 10,
            p95_response_time_upper_bound_ms: 20,
            maximum_response_time_ms: 80.0,
          },
          error: null,
        }),
      };
    });
  });

  afterEach(() => {
    sessionClient.clearSession();
    window.history.replaceState(null, '', window.location.pathname + window.location.search);
    globalThis.fetch = originalFetch;
  });

  it('未認證時應阻擋受保護的工作區並渲染 LoginPage', () => {
    render(<App />);

    expect(
      screen.getByRole('heading', { name: '月子工會管理系統' })
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '營運作業' })).not.toBeInTheDocument();
  });

  it('未認證時即使存取深層 Hash (如 #finance) 仍受路由守衛攔截', () => {
    window.location.hash = '#finance';
    render(<App />);

    expect(
      screen.getByRole('heading', { name: '月子工會管理系統' })
    ).toBeInTheDocument();
    expect(screen.queryByText('帳務中心')).not.toBeInTheDocument();
  });

  it.each(['', '#order-workbench-v2?case=CASE-32&work=service&substitute=81'])(
    '登入成功後解鎖待辦看板並保留代班入口（%s）', async (entryHash) => {
    window.location.hash = entryHash;
    render(<App />);

    // Stage 1
    fireEvent.change(screen.getByLabelText('帳號 (Username)'), { target: { value: 'admin' } });
    fireEvent.change(screen.getByLabelText('密碼 (Password)'), { target: { value: 'secret' } });
    fireEvent.click(screen.getByRole('button', { name: /下一步：雙重驗證/ }));

    // Stage 2
    await waitFor(() => {
      expect(screen.getByLabelText('六位數驗證碼')).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText('六位數驗證碼'), { target: { value: '999999' } });

    fireEvent.click(screen.getByRole('button', { name: /驗證並登入/ }));

    await waitFor(() => {
      expect(screen.getByRole('button', { name: '營運作業' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '帳務作業' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '稽核與系統' })).toBeInTheDocument();
    });
    expect(window.location.hash).toBe(entryHash || '#order-workbench-v2');
  });

  it('在已認證狀態下，點擊側邊欄應切換頁面並同步更新 URL Hash', async () => {
    sessionClient.setSession('valid-token', {
      id: 1,
      username: 'admin',
      display_name: '系統管理員',
      role: 'system_admin',
      capabilities: ['system.administration'],
    });
    window.location.hash = '#scheduling';

    render(<App />);

    expect(screen.getByRole('button', { name: '營運作業' })).toBeInTheDocument();
    expect(screen.getByTitle('排班日曆')).toHaveClass('active');
    expect(screen.queryByTitle('訂單管理')).not.toBeInTheDocument();

    const workbenchNav = screen.getByTitle('待辦看板');
    fireEvent.click(workbenchNav);

    expect(window.location.hash).toBe('#order-workbench-v2');
    await waitFor(() => expect(workbenchNav).toHaveClass('active'));
  });

  it('待辦看板跨頁保留篩選，權限版本變更後清除前一範圍的篩選', async () => {
    const admin = {
      id: 1,
      username: 'admin',
      display_name: '系統管理員',
      role: 'system_admin',
      capabilities: ['system.administration'],
      access_control_version: 1,
    } satisfies Parameters<typeof sessionClient.setSession>[1];
    sessionClient.setSession('valid-token', admin);
    window.history.replaceState(null, '', '#order-workbench-v2');
    render(<App />);

    const search = () => screen.getByRole('textbox', { name: '搜尋案件編號或姓名' });
    fireEvent.change(search(), { target: { value: '先前的篩選' } });
    fireEvent.click(screen.getByTitle('排班日曆'));
    await waitFor(() => {
      expect(screen.queryByRole('textbox', { name: '搜尋案件編號或姓名' })).not.toBeInTheDocument();
    });
    fireEvent.click(screen.getByTitle('待辦看板'));
    await waitFor(() => expect(search()).toHaveValue('先前的篩選'));

    act(() => sessionClient.setSession('valid-token', {
      ...admin, access_control_version: 2,
    }));
    await waitFor(() => expect(search()).toHaveValue(''));
  });

  it('切換頂部主作業區分頁應切換側邊欄與頁面視圖', async () => {
    sessionClient.setSession('valid-token', {
      id: 1,
      username: 'admin',
      display_name: '系統管理員',
      role: 'system_admin',
      capabilities: ['system.administration'],
    });

    render(<App />);

    const financeTab = screen.getByRole('button', { name: /帳務作業/ });
    fireEvent.click(financeTab);

    await waitFor(() => expect(screen.getByTitle('帳務中心')).toBeInTheDocument());
  });

  it('一般帳號的帳號中心深連結導回待辦看板，不載入帳號資料', async () => {
    sessionClient.setSession('ordinary-token', {
      id: 2,
      username: 'staff-user',
      display_name: '一般帳號',
      role: 'system_admin',
      capabilities: ['system.administration'],
      is_root: false,
    });
    window.history.replaceState(null, '', '#/account-management?tab=accounts');

    render(<App />);

    await waitFor(() => expect(window.location.hash).toBe('#order-workbench-v2'));
    expect(screen.getByTitle('待辦看板')).toHaveClass('active');
    expect(screen.queryByRole('heading', { name: /系統帳號與安全管理/ })).not.toBeInTheDocument();
    expect(vi.mocked(globalThis.fetch).mock.calls.some(([url]) =>
      String(url).includes('/api/v1/admin/accounts'),
    )).toBe(false);

    fireEvent.click(screen.getByRole('button', { name: '稽核與系統' }));
    expect(await screen.findByTitle('資料庫備份')).toBeInTheDocument();
    await waitFor(() => expect(window.location.hash).toBe('#contract-templates'));
    expect(screen.queryByTitle('帳號權限')).not.toBeInTheDocument();

    act(() => {
      window.location.hash = '#account-management';
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });
    await waitFor(() => expect(window.location.hash).toBe('#order-workbench-v2'));
    expect(screen.queryByRole('heading', { name: /系統帳號與安全管理/ })).not.toBeInTheDocument();
    expect(vi.mocked(globalThis.fetch).mock.calls.some(([url]) =>
      String(url).includes('/api/v1/admin/accounts'),
    )).toBe(false);
  });

  it('root 的帳號中心深連結仍可進入，並顯示側邊欄入口', async () => {
    sessionClient.setSession('root-token', {
      id: 1,
      username: 'root-user',
      display_name: '根帳號',
      role: 'system_admin',
      capabilities: ['system.administration'],
      is_root: true,
    });
    window.history.replaceState(null, '', '#account-management');

    render(<App />);

    expect(await screen.findByRole('heading', { name: /系統帳號與安全管理/ })).toBeInTheDocument();
    expect(screen.getByTitle('帳號權限')).toHaveClass('active');
    expect(window.location.hash).toBe('#account-management');
  });

  it('觸發 hashchange 事件時應響應式更新對應頁面視圖', async () => {
    sessionClient.setSession('valid-token', {
      id: 1,
      username: 'admin',
      display_name: '系統管理員',
      role: 'system_admin',
      capabilities: ['system.administration'],
    });

    render(<App />);

    act(() => {
      window.location.hash = '#scheduling';
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });

    await waitFor(() => {
      const activeNav = screen.getByTitle('排班日曆');
      expect(activeNav).toHaveClass('active');
    });
  });

  it('帶 bounded query 的 scheduling hash 仍應識別為排班頁', async () => {
    sessionClient.setSession('valid-token', {
      id: 1,
      username: 'admin',
      display_name: '系統管理員',
      role: 'system_admin',
      capabilities: ['system.administration'],
    });
    window.location.hash = '#scheduling?tab=leave_sub&case_no=CASE-DL-001';

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTitle('排班日曆')).toHaveClass('active');
    });
  });

  describe('已登入時解析 hash 路由', () => {
    const unknownPaths = ['hasOwnProperty', 'constructor', 'toString', '__proto__', 'unknown-page'];

    beforeEach(() => {
      sessionClient.setSession('valid-token', {
        id: 1,
        username: 'admin',
        display_name: '系統管理員',
        role: 'system_admin',
        capabilities: ['system.administration'],
      });
    });

    it.each(unknownPaths)('首次開啟 #%s 時顯示待辦看板', async (path) => {
      window.history.replaceState(null, '', `#${path}`);
      await act(async () => {
        render(<App />);
      });

      expect(screen.getByRole('heading', { name: '待辦看板' })).toBeInTheDocument();
      expect(screen.getByTitle('待辦看板')).toHaveClass('active');
    });

    it.each(unknownPaths)('從排班頁切換至 #%s 時顯示待辦看板', async (path) => {
      window.history.replaceState(null, '', '#scheduling');
      await act(async () => {
        render(<App />);
      });
      expect(screen.getByTitle('排班日曆')).toHaveClass('active');

      await act(async () => {
        window.history.replaceState(null, '', `#${path}`);
        window.dispatchEvent(new HashChangeEvent('hashchange'));
      });

      expect(screen.getByRole('heading', { name: '待辦看板' })).toBeInTheDocument();
      expect(screen.getByTitle('待辦看板')).toHaveClass('active');
    });

    it.each([
      ['#line-management?tab=hasOwnProperty', 'LINE 營運'],
      ['#line?tab=constructor', 'LINE 營運'],
      ['#line-management?tab=toString', 'LINE 營運'],
      ['#line?tab=__proto__', 'LINE 營運'],
      ['#line?tab=unknown-tab', 'LINE 營運'],
    ])('%s 選取「%s」', (hash, navTitle) => {
      window.history.replaceState(null, '', hash);
      render(<App />);

      expect(screen.getByTitle(navTitle)).toHaveClass('active');
    });

    it('舊寄送分頁改由通知事項承接', async () => {
      window.history.replaceState(null, '', '#line?tab=delivery');
      render(<App />);
      expect(await screen.findByRole('heading', { name: '通知事項' })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '寄送與異常' })).not.toBeInTheDocument();
    });
  });

  it('目前人員 token 收到 401 時立即清除舊 shell；晚到的舊 token 不影響新 Session', async () => {
    sessionClient.setSession('current-human-token', {
      id: 1,
      username: 'admin',
      display_name: '系統管理員',
      role: 'system_admin',
      capabilities: ['system.administration'],
    });
    render(<App />);
    expect(screen.getByRole('button', { name: '營運作業' })).toBeInTheDocument();

    act(() => window.dispatchEvent(new CustomEvent(ADMIN_SESSION_UNAUTHORIZED_EVENT, {
      detail: { rejectedToken: 'older-human-token' },
    })));
    expect(sessionClient.getToken()).toBe('current-human-token');
    expect(screen.getByRole('button', { name: '營運作業' })).toBeInTheDocument();

    act(() => window.dispatchEvent(new CustomEvent(ADMIN_SESSION_UNAUTHORIZED_EVENT, {
      detail: { rejectedToken: 'current-human-token' },
    })));
    await waitFor(() => {
      expect(sessionClient.isAuthenticated()).toBe(false);
      expect(window.location.hash).toBe('#login');
      expect(screen.queryByRole('button', { name: '營運作業' })).not.toBeInTheDocument();
      expect(screen.getByRole('heading', { name: '月子工會管理系統' })).toBeInTheDocument();
    });
  });

  it('點擊登出按鈕應清除會話、卸載主版面並跳轉至 #login', async () => {
    sessionClient.setSession('valid-token', {
      id: 1,
      username: 'admin',
      display_name: '系統管理員',
      role: 'system_admin',
      capabilities: ['system.administration'],
    });

    render(<App />);

    fireEvent.click(screen.getByText('系統管理員'));
    const logoutBtn = screen.getByRole('button', { name: '登出' });
    await act(async () => {
      fireEvent.click(logoutBtn);
    });
    expect(screen.getByRole('dialog', { name: '要登出嗎？' })).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '確認登出' }));
    });

    await waitFor(() => {
      expect(sessionClient.isAuthenticated()).toBe(false);
      expect(window.location.hash).toBe('#login');
      expect(screen.getByRole('heading', { name: '月子工會管理系統' })).toBeInTheDocument();
    });
  });
});
