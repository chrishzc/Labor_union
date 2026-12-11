import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../../../../../../../App';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { useUnsavedDraft } from '../../../../../../../components/UnsavedChanges';
import { LineNotificationFailureActions } from '../../../../../../../components/LineNotificationFailureActions';
import { lineOrderGroupQueryClient } from '../../../../../../../api/line_order_groups/line_order_group_query_client';
import { transport } from '../../../../../../../api/shared/transport';

const lineNavigationFixture = vi.hoisted(() => ({ useRealPage: false }));

vi.mock('../../../../../../../components/StaffIdentityProvider', async original => ({
  ...await original<typeof import('../../../../../../../components/StaffIdentityProvider')>(),
  StaffIdentityProvider: ({ children }: { children: ReactNode }) => children,
}));
vi.mock('../../../../../../../components/MasterLayout', async original => ({
  ...await original<typeof import('../../../../../../../components/MasterLayout')>(),
  MasterLayout: ({ children, onSelectPage, onSelectSection, onLogout }: {
    children: ReactNode; onSelectPage: (page: string) => void; onSelectSection: (section: string) => void; onLogout: () => void;
  }) => <><button onClick={() => onSelectPage('staff')}>主選單月嫂</button><button onClick={() => onSelectSection('finance')}>主分區帳務</button><button onClick={onLogout}>確認登出</button>{children}</>,
}));
vi.mock('../../../../../../../pages/ClientRegistryPage', () => ({ ClientRegistryPage: () => <EditablePage /> }));
vi.mock('../../../../../../../pages/OrderWorkbenchV2Page', () => ({ OrderWorkbenchV2Page: () => <EditablePage /> }));
vi.mock('../../../../../../../pages/StaffPage', () => ({ StaffPage: () => <h1>月嫂頁面</h1> }));
vi.mock('../../../../../../../pages/FinancePage', () => ({ FinancePage: () => <h1>帳務頁面</h1> }));
vi.mock('../../../../../../../pages/LineManagementPage', async original => {
  const { LineManagementPage } = await original<typeof import('../../../../../../../pages/LineManagementPage')>();
  return {
    LineManagementPage: function LineManagementPageFixture(props: Parameters<typeof LineManagementPage>[0]) {
      return lineNavigationFixture.useRealPage ? <>
        <LineManagementPage {...props} />
        <LineNotificationFailureActions issueKey="synthetic-recipient-issue" showRelatedTasks={false} onCommitted={async () => {}} />
      </> : <HashTabFixture />;
    },
  };
});

function HashTabFixture() {
  const [tab] = useState(() => new URLSearchParams(window.location.hash.split('?')[1]).get('tab'));
  return <><h1>{tab}</h1><EditablePage /></>;
}
vi.mock('../../../../../../../pages/LoginPage', () => ({ LoginPage: () => <h1>登入頁面</h1> }));

function EditablePage() {
  const [text, setText] = useState('原始值');
  useUnsavedDraft('編輯中的頁面', { '欄位': text });
  return <label>編輯欄位<input value={text} onChange={event => setText(event.target.value)} /></label>;
}
const warning = () => screen.getByRole('dialog', { name: '尚有未儲存的變更' });
const edit = async () => {
  fireEvent.change(await screen.findByLabelText('編輯欄位'), { target: { value: '尚未儲存' } });
};

describe('App 未儲存變更導航', () => {
  beforeEach(() => {
    window.history.replaceState(null, '', '#clients?case=TEST');
    vi.spyOn(sessionClient, 'isAuthenticated').mockReturnValue(true);
    vi.spyOn(sessionClient, 'logout').mockResolvedValue();
  });

  it('主選單切頁先保留編輯頁；取消保留網址與內容，捨棄才切換', async () => {
    render(<App />);
    await edit();
    fireEvent.click(screen.getByRole('button', { name: '主選單月嫂' }));
    await screen.findByRole('dialog', { name: '尚有未儲存的變更' });
    expect(window.location.hash).toBe('#clients?case=TEST');
    expect(screen.getByLabelText('編輯欄位')).toHaveValue('尚未儲存');
    fireEvent.click(within(warning()).getByRole('button', { name: '繼續編輯' }));
    expect(screen.queryByRole('heading', { name: '月嫂頁面' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '主選單月嫂' }));
    await screen.findByRole('dialog', { name: '尚有未儲存的變更' });
    fireEvent.click(within(warning()).getByRole('button', { name: '捨棄變更並離開' }));
    await screen.findByRole('heading', { name: '月嫂頁面' });
    expect(window.location.hash).toBe('#staff');
  });

  it('直接 hash／瀏覽器歷史導航也會在卸載前攔截', async () => {
    render(<App />);
    await edit();
    await act(async () => {
      const oldURL = window.location.href;
      window.history.replaceState(null, '', '#finance');
      window.dispatchEvent(new HashChangeEvent('hashchange', { oldURL, newURL: window.location.href }));
    });
    expect(warning()).toBeInTheDocument();
    expect(screen.getByLabelText('編輯欄位')).toHaveValue('尚未儲存');
    fireEvent.click(within(warning()).getByRole('button', { name: '捨棄變更並離開' }));
    await screen.findByRole('heading', { name: '帳務頁面' });
  });

  it('LINE 服務管理同頁連結只在守衛確認後載入新分頁參數', async () => {
    const previous = '#line-management?tab=order_groups&group_q=OLD';
    const next = '#line-management?tab=binding&binding_q=NEW';
    window.history.replaceState(null, '', previous);
    render(<App />);
    await screen.findByRole('heading', { name: 'order_groups' });
    await edit();
    const followLink = () => act(() => {
      const oldURL = window.location.href;
      window.history.replaceState(null, '', next);
      window.dispatchEvent(new HashChangeEvent('hashchange', { oldURL, newURL: window.location.href }));
    });
    followLink();
    expect(window.location.hash).toBe(previous);
    fireEvent.click(within(warning()).getByRole('button', { name: '繼續編輯' }));
    expect(screen.getByLabelText('編輯欄位')).toHaveValue('尚未儲存');
    followLink();
    fireEvent.click(within(warning()).getByRole('button', { name: '捨棄變更並離開' }));
    await screen.findByRole('heading', { name: 'binding' });
    expect(window.location.hash).toBe(next);
    expect(screen.getByLabelText('編輯欄位')).toHaveValue('原始值');
  });

  it('登出不會先清除會話；確認捨棄後才呼叫原登出流程', async () => {
    render(<App />);
    await edit();
    fireEvent.click(screen.getByRole('button', { name: '確認登出' }));
    expect(sessionClient.logout).not.toHaveBeenCalled();
    fireEvent.click(within(warning()).getByRole('button', { name: '繼續編輯' }));
    expect(sessionClient.logout).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '確認登出' }));
    fireEvent.click(within(warning()).getByRole('button', { name: '捨棄變更並離開' }));
    await screen.findByRole('heading', { name: '登入頁面' });
    expect(sessionClient.logout).toHaveBeenCalledOnce();
  });

  it('乾淨頁面切換主分區不顯示警告，也不重複切換', async () => {
    render(<App />);
    fireEvent.click(screen.getByRole('button', { name: '主分區帳務' }));
    await waitFor(() => expect(screen.getByRole('heading', { name: '帳務頁面' })).toBeInTheDocument());
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('從通知收件異常的真實連結導航，確認捨棄後才以指定案號查詢正式群組元件', async () => {
    const previous = '#line-management?tab=order_groups&group_q=OLD';
    const caseNo = 'CASE-5391';
    const next = '#line-management?tab=order_groups&group_q=' + caseNo;
    const issueKey = 'synthetic-recipient-issue';
    window.history.replaceState(null, '', previous);
    lineNavigationFixture.useRealPage = true;
    const token = vi.spyOn(sessionClient, 'getToken').mockReturnValue('test-transport-only');
    const failureQuery = vi.spyOn(transport, 'get').mockResolvedValue({
      data: {
        case_no: caseNo, notification_reason: 'recipient_unavailable', related_task_ids: [], sources: [],
        handling: { target_kind: 'notification_failure', target_identity: issueKey, needs_attention: true,
          allowed_actions: ['close'], blocked_reason: null },
      },
    });
    const failurePreview = vi.spyOn(transport, 'post').mockResolvedValue({
      data: {
        issue_key: issueKey, case_no: caseNo, notification_reason: 'recipient_unavailable',
        owner_snapshot_token: 'snapshot', preview_fingerprint: 'preview', source_event_ids: [], tasks: [],
      },
    });
    const list = vi.spyOn(lineOrderGroupQueryClient, 'workspaceList').mockImplementation(async request => {
      const items = request?.search === caseNo ? [{
        case_no: caseNo, status: 'attention' as const, binding_version: 0, can_unbind: false,
        can_delete_history: false, customer_name: null, bound_at: null, last_invitation_at: null,
        members: [], latest_event: null,
      }] : [];
      return { items, page: 1, page_size: 25, total: items.length, total_pages: items.length };
    });

    const mounted = render(<App />);
    try {
      const link = await screen.findByRole('link', { name: '本案案件群組設定' });
      expect(link).toHaveAttribute('href', next);
      expect(failureQuery).toHaveBeenCalledWith(`/api/v1/line/notification-task-actions/notification-failures/${issueKey}/query`, expect.anything());
      await waitFor(() => expect(list).toHaveBeenCalledWith(expect.objectContaining({ search: 'OLD' }), expect.anything()));
      fireEvent.click(screen.getByRole('button', { name: '不再寄送／結清' }));
      const reason = await screen.findByRole('textbox', { name: '結清原因（選填）' });
      fireEvent.change(reason, { target: { value: '尚未儲存的隔離測試草稿' } });

      fireEvent.click(link);
      await screen.findByRole('dialog', { name: '尚有未儲存的變更' });
      expect(window.location.hash).toBe(previous);
      fireEvent.click(within(warning()).getByRole('button', { name: '繼續編輯' }));
      expect(reason).toHaveValue('尚未儲存的隔離測試草稿');
      expect(screen.getByRole('searchbox', { name: '搜尋案件編號' })).toHaveValue('OLD');
      expect(list.mock.calls.some(([request]) => request?.search === caseNo)).toBe(false);

      fireEvent.click(link);
      await screen.findByRole('dialog', { name: '尚有未儲存的變更' });
      fireEvent.click(within(warning()).getByRole('button', { name: '捨棄變更並離開' }));
      expect(await screen.findByRole('rowheader', { name: caseNo })).toBeInTheDocument();
      expect(screen.getByRole('searchbox', { name: '搜尋案件編號' })).toHaveValue(caseNo);
      expect(window.location.hash).toBe(next);
      expect(list).toHaveBeenCalledWith(expect.objectContaining({ search: caseNo }), expect.anything());
      expect(screen.queryByRole('textbox', { name: '結清原因（選填）' })).not.toBeInTheDocument();
      expect(failurePreview).toHaveBeenCalledOnce();
      expect(failurePreview.mock.calls[0]?.[0]).toContain('/skip/preview');
    } finally {
      mounted.unmount();
      lineNavigationFixture.useRealPage = false;
      token.mockRestore();
      failureQuery.mockRestore();
      failurePreview.mockRestore();
      list.mockRestore();
    }
  });
});
