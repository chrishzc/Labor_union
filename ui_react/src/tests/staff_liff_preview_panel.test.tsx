/**
 * File: staff_liff_preview_panel.test.tsx
 * Description: 驗證後台月嫂 LIFF 唯讀預覽元件的搜尋篩選、綁定診斷、同源 iframe src 與 postMessage token 傳遞。
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { StaffLiffPreviewPanel } from '../components/StaffLiffPreviewPanel';
import type { StaffLiffPreviewClient } from '../api/line_staff_liff_preview/staff_liff_preview_client';
import type { StaffLiffPreviewContext } from '../api/line_staff_liff_preview/staff_liff_preview_schemas';
import { sessionClient } from '../api/auth/session_client';
import { transport } from '../api/shared/transport';
import { createStaffDirectoryClient, type StaffDirectoryClient } from '../api/staff_directory/staff_directory_client';

const STAFF_LIST = [
  { id: 42, union_no: 'E038', name: '林敏真', phone: '0911111111', education: '大學' },
  { id: 55, union_no: 'E099', name: '陳淑芬', phone: '0922222222', education: '專科' },
];

const CONTEXTS: Record<number, StaffLiffPreviewContext> = {
  42: {
    staff_id: 42,
    union_no: 'E038',
    staff_name: '林敏真',
    status: 'active',
    has_line_user_id: true,
    binding_resolved: true,
  },
  55: {
    staff_id: 55,
    union_no: 'E099',
    staff_name: '陳淑芬',
    status: 'active',
    has_line_user_id: false,
    binding_resolved: false,
  },
};

afterEach(() => {
  vi.restoreAllMocks();
});

describe('StaffLiffPreviewPanel', () => {
  it('支援搜尋月嫂、顯示 LINE 綁定狀態、切換四個頁籤並於 onLoad 同源傳送 token（URL 不含 token）', async () => {
    const queryPage = vi.fn().mockResolvedValue({ items: STAFF_LIST, next_cursor: null }) as unknown as StaffDirectoryClient['queryPage'];
    const previewClient: StaffLiffPreviewClient = {
      getContext: vi.fn(async (staffId: number) => CONTEXTS[staffId]),
    };
    const secretToken = 'admin-jwt-secret-token-xyz';

    render(
      <StaffLiffPreviewPanel
        staffDirectory={{ queryPage }}
        previewClient={previewClient}
        getToken={() => secretToken}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId('staff-liff-binding-badge')).toHaveTextContent('LINE 已綁定');
    });

    const scheduleIframe = screen.getByTitle('月嫂排班月曆唯讀預覽') as HTMLIFrameElement;
    expect(scheduleIframe.getAttribute('src')).toBe(
      '/api/v1/line/identity/studio-preview/staff-schedule?admin_preview=1&staff_id=42',
    );
    expect(scheduleIframe.getAttribute('src')).not.toContain(secretToken);

    const postMessageSpy = vi.fn();
    Object.defineProperty(scheduleIframe, 'contentWindow', {
      configurable: true,
      value: { postMessage: postMessageSpy },
    });
    fireEvent.load(scheduleIframe);
    expect(postMessageSpy).toHaveBeenCalledWith(
      { type: 'union:staff-liff-preview-auth', token: secretToken },
      window.location.origin,
    );

    // 切換頁籤：案件查詢
    fireEvent.click(screen.getByRole('tab', { name: '案件查詢' }));
    const ordersIframe = screen.getByTitle('月嫂案件查詢唯讀預覽') as HTMLIFrameElement;
    expect(ordersIframe.getAttribute('src')).toBe(
      '/api/v1/line/identity/studio-preview/staff-orders?admin_preview=1&staff_id=42',
    );
    expect(ordersIframe.getAttribute('src')).not.toContain(secretToken);

    // 切換頁籤：薪資查詢
    fireEvent.click(screen.getByRole('tab', { name: '薪資查詢' }));
    const payoutIframe = screen.getByTitle('月嫂薪資查詢唯讀預覽') as HTMLIFrameElement;
    expect(payoutIframe.getAttribute('src')).toBe(
      '/api/v1/line/identity/studio-preview/staff-payout?admin_preview=1&staff_id=42',
    );

    // 切換頁籤：我的資料
    fireEvent.click(screen.getByRole('tab', { name: '我的資料' }));
    const profileIframe = screen.getByTitle('月嫂我的資料唯讀預覽') as HTMLIFrameElement;
    expect(profileIframe.getAttribute('src')).toBe(
      '/api/v1/line/identity/studio-preview/staff-profile?admin_preview=1&staff_id=42',
    );
    expect(profileIframe.getAttribute('src')).not.toContain(secretToken);
    const profilePostMessageSpy = vi.fn();
    Object.defineProperty(profileIframe, 'contentWindow', {
      configurable: true,
      value: { postMessage: profilePostMessageSpy },
    });
    fireEvent.load(profileIframe);
    expect(profilePostMessageSpy).toHaveBeenCalledWith(
      { type: 'union:staff-liff-preview-auth', token: secretToken },
      window.location.origin,
    );

    // 切回薪資查詢後再驗證切換月嫂
    fireEvent.click(screen.getByRole('tab', { name: '薪資查詢' }));

    // 搜尋並切換至未綁定月嫂 E099
    fireEvent.change(screen.getByLabelText('快速篩選（工會編號或姓名，選填）'), {
      target: { value: 'E099' },
    });
    fireEvent.change(screen.getByLabelText(/選擇月嫂/), {
      target: { value: '55' },
    });

    await waitFor(() => {
      expect(screen.getByTestId('staff-liff-binding-badge')).toHaveTextContent('LINE 未綁定');
    });

    const staff55Iframe = screen.getByTitle('月嫂薪資查詢唯讀預覽') as HTMLIFrameElement;
    expect(staff55Iframe.getAttribute('src')).toBe(
      '/api/v1/line/identity/studio-preview/staff-payout?admin_preview=1&staff_id=55',
    );
    expect(staff55Iframe.getAttribute('src')).not.toContain(secretToken);
  });

  it('綁定狀態不一致時顯示異常提示，且拒絕非同源或無關 postMessage', async () => {
    const queryPage = vi.fn().mockResolvedValue({ items: [STAFF_LIST[0]], next_cursor: null }) as unknown as StaffDirectoryClient['queryPage'];
    const previewClient: StaffLiffPreviewClient = {
      getContext: vi.fn().mockResolvedValue({
        ...CONTEXTS[42],
        has_line_user_id: true,
        binding_resolved: false,
      }),
    };

    render(
      <StaffLiffPreviewPanel
        initialStaffId={42}
        staffDirectory={{ queryPage }}
        previewClient={previewClient}
        getToken={() => 'tok-123'}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId('staff-liff-binding-badge')).toHaveTextContent('LINE 綁定狀態異常');
    });

    const iframe = screen.getByTitle('月嫂排班月曆唯讀預覽') as HTMLIFrameElement;
    const postMessageSpy = vi.fn();
    Object.defineProperty(iframe, 'contentWindow', {
      configurable: true,
      value: { postMessage: postMessageSpy },
    });

    // Foreign origin must be ignored
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: 'https://evil.example',
        data: { type: 'union:staff-liff-preview-ready', staff_id: 42 },
      }),
    );
    expect(postMessageSpy).not.toHaveBeenCalled();

    // Same origin + matching iframe window sends auth token
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        source: iframe.contentWindow,
        data: { type: 'union:staff-liff-preview-ready', staff_id: 42 },
      }),
    );
    expect(postMessageSpy).toHaveBeenCalledWith(
      { type: 'union:staff-liff-preview-auth', token: 'tok-123' },
      window.location.origin,
    );
  });

  it('使用真實 DefaultStaffDirectoryClient 實例時不會發生 paginationBySignal 未綁定錯誤，且可直接下拉選擇月嫂', async () => {
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('admin-token');
    vi.spyOn(transport, 'get').mockResolvedValue({
      success: true,
      message: 'ok',
      data: {
        items: STAFF_LIST,
        next_cursor: null,
      },
    });
    const previewClient: StaffLiffPreviewClient = {
      getContext: vi.fn(async (staffId: number) => CONTEXTS[staffId]),
    };

    render(
      <StaffLiffPreviewPanel
        staffDirectory={createStaffDirectoryClient()}
        previewClient={previewClient}
        getToken={() => 'admin-token'}
      />,
    );

    const select = (await screen.findByLabelText('選擇月嫂（2 / 2）')) as HTMLSelectElement;
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(select.value).toBe('42');

    // 不輸入搜尋字，直接從下拉選單切換至 E099 陳淑芬
    fireEvent.change(select, { target: { value: '55' } });
    await waitFor(() => {
      expect(screen.getByTestId('staff-liff-binding-badge')).toHaveTextContent('LINE 未綁定');
    });
    expect((screen.getByTitle('月嫂排班月曆唯讀預覽') as HTMLIFrameElement).getAttribute('src')).toBe(
      '/api/v1/line/identity/studio-preview/staff-schedule?admin_preview=1&staff_id=55',
    );
  });
});
