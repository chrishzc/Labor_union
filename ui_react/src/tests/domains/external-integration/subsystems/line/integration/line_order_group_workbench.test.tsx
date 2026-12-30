/** 案件群組的查詢、解除綁定與歷程管理驗收。 */
import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { LineOrderGroupWorkbench } from '../../../../../../components/LineOrderGroupWorkbench';
import { OpeningGreetingGroupCheck } from '../../../../../../components/LineNotificationWorkStatus';
import { LineOrderGroupQueryError } from '../../../../../../api/line_order_groups/line_order_group_query_errors';
import type { LineOrderGroupWorkspaceClient } from '../../../../../../api/line_order_groups/line_order_group_query_client';
import { lineOrderGroupQueryClient } from '../../../../../../api/line_order_groups/line_order_group_query_client';
import { sessionClient } from '../../../../../../api/auth/session_client';
import { transport } from '../../../../../../api/shared/transport';
import type { LineOrderGroupStatus, LineOrderGroupWorkspaceRecord, LineOrderGroupWorkspaceEvent } from '../../../../../../api/line_order_groups/line_order_group_query_schemas';

const event: LineOrderGroupWorkspaceEvent = { event_key: 'runtime:1', case_no: 'CASE-1', event_type: 'member_left', occurred_at: '2026-10-15T02:00:00Z', participant_role: 'staff', participant_name: '測試月嫂' };
const record: LineOrderGroupWorkspaceRecord = { case_no: 'CASE-1', status: 'attention', binding_version: 6, can_unbind: false, can_delete_history: false, customer_name: '測試客戶', bound_at: '2026-10-14T02:00:00Z', last_invitation_at: '2026-10-14T03:00:00Z', members: [{ role: 'customer', name: '測試客戶', membership_status: 'joined', line_bound: true }, { role: 'staff', name: '測試月嫂', membership_status: 'left', line_bound: true }], latest_event: event };
const released: LineOrderGroupWorkspaceRecord = {
  ...record, status: 'unbound', binding_version: 7, can_delete_history: true,
  bound_at: null, last_invitation_at: null, latest_event: { ...event, event_key: 'binding:10', event_type: 'released' },
};
const page = (items: LineOrderGroupWorkspaceRecord[] = [record], number = 1, total = items.length) => ({ items, page: number, page_size: 25, total, total_pages: Math.ceil(total / 25) });
function client(): LineOrderGroupWorkspaceClient {
  return {
    workspaceList: vi.fn().mockResolvedValue(page()),
    workspaceDetail: vi.fn().mockResolvedValue(record),
    workspaceEvents: vi.fn().mockResolvedValue({ items: [event], page: 1, page_size: 25, total: 1, total_pages: 1 }),
    workspaceUnbind: vi.fn().mockResolvedValue(released),
    workspaceDeleteHistory: vi.fn().mockResolvedValue({ deleted_events: 3 }),
    workspaceSyncMembers: vi.fn().mockResolvedValue({ ...record, unverified_count: 0 }),
  };
}
function mount(api = client(), startPage = 1, initialCaseNo?: string) {
  function Workspace() {
    const [search, setSearch] = useState(''); const [status, setStatus] = useState<LineOrderGroupStatus | 'all'>('all'); const [number, setNumber] = useState(startPage);
    return <LineOrderGroupWorkbench client={api} initialCaseNo={initialCaseNo} search={search} status={status} page={number} onSearchChange={setSearch} onStatusChange={setStatus} onPageChange={setNumber} />;
  }
  return { api, ...render(<Workspace />) };
}
afterEach(() => vi.restoreAllMocks());

describe('案件群組精簡工作區', () => {
  it('開工前查詢建群狀態，尚未綁定時顯示 LINE 操作提示', async () => {
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('fixture-session');
    const read = vi.spyOn(transport, 'get').mockResolvedValue({ case_no: 'CASE-1', status: 'unbound' });
    const commit = vi.spyOn(transport, 'post');
    const page = render(<OpeningGreetingGroupCheck caseNo="CASE-1" revision={1} />);
    expect(await screen.findByText('開工前請先綁定 LINE 案件群組')).toBeVisible();
    expect(screen.getByRole('status')).toHaveTextContent('在 LINE 案件群組輸入「綁定訂單」');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(read).toHaveBeenCalledExactlyOnceWith('/api/v1/line/order-groups/CASE-1/status', expect.any(Object));
    read.mockResolvedValue({ case_no: 'CASE-1', status: 'bound' });
    page.rerender(<OpeningGreetingGroupCheck caseNo="CASE-1" revision={2} />);
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    expect(screen.queryByText('開工前請先綁定 LINE 案件群組')).not.toBeInTheDocument();
    expect(commit).not.toHaveBeenCalled();
  });

  it('群組狀態讀取失敗時保留無法確認與本案核對入口', async () => {
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('fixture-session');
    vi.spyOn(lineOrderGroupQueryClient, 'caseStatus').mockRejectedValue(
      new LineOrderGroupQueryError('order_not_found', '找不到此案件。', false, 404),
    );
    render(<OpeningGreetingGroupCheck caseNo="CASE-1" revision={1} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('目前無法確認本案 LINE 群組狀態');
    expect(screen.getByRole('link', { name: '前往本案群組核對' })).toHaveAttribute('href', '#line-management?tab=order_groups&group_q=CASE-1&group_open=CASE-1');
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('opens a notification deep link only after reading back the exact case', async () => {
    const api = client();
    mount(api, 1, 'CASE-1');
    expect(await screen.findByRole('dialog', { name: '案件 CASE-1' })).toBeVisible();
    expect(api.workspaceDetail).toHaveBeenCalledExactlyOnceWith('CASE-1', expect.any(Object));
  });

  it('only resends the selected failed invitation and does not offer resend for an unknown result', async () => {
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('fixture-session');
    vi.spyOn(sessionClient, 'getCurrentUser').mockReturnValue({
      id: 7, username: 'fixture', display_name: '測試人員', role: 'staff',
      is_root: false, access_control_version: 1, capabilities: ['line.order_group.bind'],
    });
    let queued = false;
    const post = vi.spyOn(transport, 'post').mockImplementation(async () => {
      queued = true;
      return { data: { task_id: 18, status: 'pending' } };
    });
    vi.spyOn(transport, 'get').mockImplementation(async (_url, options) => ({
      data: {
        items: options?.params?.source_type !== 'line_order_group_invitation' ? [] : [
          { id: 'delivery:17', source: 'delivery', reference_id: 17, title: '群組邀請', person: '測試月嫂',
            delivery_status: 'uncertain' },
          { id: queued ? 'delivery:18' : 'delivery:16', source: 'delivery', reference_id: queued ? 18 : 16,
            title: '群組邀請', person: '測試客戶', delivery_status: queued ? 'pending' : 'failed' },
        ],
        next_cursor: null,
      },
    }));
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '查看案件 CASE-1 群組歷程' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(await dialog.findByText('群組邀請 · 測試月嫂結果尚未確認')).toBeVisible();
    const resend = await dialog.findByRole('button', { name: '重送這筆邀請' });
    expect(dialog.getAllByRole('button', { name: '重送這筆邀請' })).toEqual([resend]);
    fireEvent.click(resend);
    await dialog.findByText('群組邀請已重新排入寄送。');
    expect(post).toHaveBeenCalledExactlyOnceWith(
      '/api/v1/line/order-groups/workspace/CASE-1/invitations/16/resend', {}, expect.any(Object),
    );
    expect(await dialog.findByText('群組邀請 · 測試客戶：已排入，等待寄送。')).toBeVisible();
  });

  it('does not display retired service-day log gap or send reminder button', async () => {
    mount(client(), 1);
    await screen.findByRole('button', { name: '查看案件 CASE-1 群組歷程' });
    expect(screen.queryByText(/日誌連續缺漏/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '發送提醒' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '查看案件 CASE-1 群組歷程' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByText(/服務日誌提醒/)).not.toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: '發送提醒' })).not.toBeInTheDocument();
  });

  it('shows the group summary in the list and loads events only when opening the history drawer', async () => {
    const { api } = mount();
    await screen.findByRole('button', { name: '查看案件 CASE-1 群組歷程' });
    expect(screen.getAllByRole('columnheader').map(item => item.textContent)).toEqual(['案件', '客戶與月嫂', '群組狀態', '綁定與動態', '操作']);
    const row = within(screen.getByRole('row', { name: /CASE-1/ }));
    expect(row.getByText('測試客戶')).toBeInTheDocument();
    expect(row.getByText('未設定 測試月嫂')).toBeInTheDocument();
    expect(row.getByText('已加入', { exact: true })).toBeInTheDocument();
    expect(row.getByText('已離開', { exact: true })).toBeInTheDocument();
    expect(row.getByText('群組綁定')).toBeInTheDocument();
    expect(row.getByText('2026/10/14 10:00')).toBeInTheDocument();
    expect(row.getByText('最近邀請')).toBeInTheDocument();
    expect(row.getByText('2026/10/14 11:00')).toBeInTheDocument();
    expect(row.getByText('未設定 測試月嫂已離開群組')).toBeInTheDocument();
    expect(row.queryByRole('button', { name: /發送|綁定|解除|刪除/ })).not.toBeInTheDocument();
    expect(api.workspaceEvents).not.toHaveBeenCalled();
    fireEvent.click(row.getByRole('button', { name: '查看案件 CASE-1 群組歷程' }));
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('未設定 測試月嫂已離開群組');
    expect(within(dialog).queryByText('未設定 測試月嫂', { exact: true })).not.toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: /解除|永久刪除/ })).not.toBeInTheDocument();
    expect(api.workspaceDetail).not.toHaveBeenCalled();
    expect(api.workspaceEvents).toHaveBeenCalledExactlyOnceWith('CASE-1', { page: 1, pageSize: 25 }, expect.any(Object));
    const help = within(dialog).getByText('綁定與邀請方式').closest('details')!;
    expect(help.open).toBe(false);
    expect(help.textContent).toContain('訂金須已確認核銷');
    expect(help.textContent).toContain('綁定訂單 CASE-1 〈本群組邀請網址〉');
    expect(help.textContent).toContain('空白或換行');
    expect(help.querySelectorAll('code')[1].textContent).toBe('發送邀請');
  });

  it('uses server search and status and resets page instead of filtering the loaded page', async () => {
    const api = client();
    vi.mocked(api.workspaceList).mockImplementation(async query => page([record], query?.page ?? 1, 26));
    mount(api, 2); await screen.findByText('CASE-1');
    fireEvent.change(screen.getByRole('searchbox', { name: '搜尋案件編號' }), { target: { value: 'CASE-26' } });
    await waitFor(() => expect(api.workspaceList).toHaveBeenLastCalledWith({ search: 'CASE-26', status: undefined, page: 1, pageSize: 25 }, expect.any(Object)));
    fireEvent.change(screen.getByRole('combobox', { name: '群組狀態' }), { target: { value: 'attention' } });
    await waitFor(() => expect(api.workspaceList).toHaveBeenLastCalledWith({ search: 'CASE-26', status: 'attention', page: 1, pageSize: 25 }, expect.any(Object)));
  });

  it('keeps unknown information explicit and never invents successful membership', async () => {
    const api = client(); vi.mocked(api.workspaceList).mockResolvedValue(page([{ ...record, customer_name: null, latest_event: null, members: [{ role: 'customer', name: null, membership_status: 'unknown', line_bound: true }] }]));
    mount(api); await screen.findByText('資料待確認');
    expect(screen.getByText('加入狀況待確認')).toBeInTheDocument();
    expect(screen.getByText('尚無紀錄')).toBeInTheDocument();
    expect(screen.queryByText('客戶與月嫂皆已加入')).not.toBeInTheDocument();
  });

  it('區分尚未綁定與已綁定但加入狀況未知，並提供身分綁定入口', async () => {
    const api = client();
    const pendingRecord: LineOrderGroupWorkspaceRecord = {
      ...record,
      members: [{ role: 'customer', name: '測試客戶', membership_status: 'unknown', line_bound: false },
        { role: 'staff', name: '測試月嫂', membership_status: 'unknown', line_bound: true }],
    };
    vi.mocked(api.workspaceList).mockResolvedValue(page([pendingRecord]));
    mount(api);
    const row = within(await screen.findByRole('row', { name: /CASE-1/ }));
    expect(row.getByText('未綁定 LINE，無法確認加入狀態')).toBeVisible();
    expect(row.getByText('加入狀況尚待核對')).toBeVisible();
    expect(row.getByRole('link', { name: '前往 LINE 身分綁定' })).toHaveAttribute('href', '#line-management?tab=binding');
    expect(row.queryByRole('button', { name: '同步成員狀態' })).not.toBeInTheDocument();
    fireEvent.click(row.getByRole('button', { name: '查看案件 CASE-1 群組歷程' }));
    expect(within(await screen.findByRole('dialog')).getByRole('link', { name: '前往 LINE 身分綁定' })).toHaveAttribute('href', '#line-management?tab=binding');
  });

  it('同步列使用該案件版本、刷新狀態，並呈現暫時無法核對的數量', async () => {
    const api = client();
    const before = { ...record, can_unbind: true };
    const after: LineOrderGroupWorkspaceRecord = { ...before, status: 'active', binding_version: 7, members: before.members.map(member => ({ ...member, membership_status: 'joined' })) };
    vi.mocked(api.workspaceList).mockResolvedValueOnce(page([before])).mockResolvedValue(page([after]));
    let settle!: (value: typeof after & { unverified_count: number }) => void;
    vi.mocked(api.workspaceSyncMembers).mockReturnValue(new Promise(resolve => { settle = resolve; }));
    mount(api);
    fireEvent.click(await screen.findByRole('button', { name: '同步成員狀態' }));
    const pendingButton = screen.getByRole('button', { name: '正在同步成員狀態…' });
    expect(pendingButton).toBeDisabled();
    fireEvent.click(pendingButton);
    expect(api.workspaceSyncMembers).toHaveBeenCalledExactlyOnceWith('CASE-1', 6);
    await act(async () => settle({ ...after, unverified_count: 1 }));
    expect(await screen.findByText(/1 位成員暫時無法核對，保留原狀態/)).toHaveTextContent('目前已加入 2 位、已離開 0 位');
    expect(await screen.findByText('客戶與月嫂皆已加入')).toBeVisible();
    expect(api.workspaceList).toHaveBeenCalledTimes(2);
  });

  it('抽屜同步成功刷新歷程，篩選後列表已無此案仍顯示該案新版本與狀態', async () => {
    const api = client();
    const before = { ...record, can_unbind: true };
    const after: LineOrderGroupWorkspaceRecord = { ...before, status: 'active', binding_version: 7, members: before.members.map(member => ({ ...member, membership_status: 'joined' })) };
    vi.mocked(api.workspaceList).mockResolvedValueOnce(page([before])).mockResolvedValue(page([]));
    vi.mocked(api.workspaceSyncMembers).mockResolvedValue({ ...after, unverified_count: 0 });
    mount(api);
    fireEvent.click(await screen.findByRole('button', { name: '查看案件 CASE-1 群組歷程' }));
    const dialog = within(await screen.findByRole('dialog'));
    fireEvent.click(dialog.getByRole('button', { name: '同步成員狀態' }));
    expect(await dialog.findByText(/案件 CASE-1 已同步成員狀態/)).toBeVisible();
    expect(dialog.getByText('運作中')).toBeVisible();
    await waitFor(() => expect(api.workspaceEvents).toHaveBeenCalledTimes(2));
    await screen.findByText('目前沒有案件群組綁定紀錄');
    fireEvent.click(dialog.getByRole('button', { name: '同步成員狀態' }));
    expect(api.workspaceSyncMembers).toHaveBeenLastCalledWith('CASE-1', 7);
  });

  it('版本衝突刷新抽屜與列表，重新讀取後才能使用最新版本', async () => {
    const api = client();
    const before = { ...record, can_unbind: true };
    const after = { ...before, binding_version: 8 };
    vi.mocked(api.workspaceList).mockResolvedValueOnce(page([before])).mockResolvedValue(page([after]));
    vi.mocked(api.workspaceDetail).mockResolvedValue(after);
    vi.mocked(api.workspaceSyncMembers).mockRejectedValueOnce(new LineOrderGroupQueryError('conflict', 'raw U-private', false, 409)).mockResolvedValue({ ...after, unverified_count: 0 });
    mount(api);
    fireEvent.click(await screen.findByRole('button', { name: '查看案件 CASE-1 群組歷程' }));
    const dialog = within(await screen.findByRole('dialog'));
    fireEvent.click(dialog.getByRole('button', { name: '同步成員狀態' }));
    expect(await dialog.findByRole('alert')).toHaveTextContent('群組綁定或歷程已變更');
    expect(dialog.queryByText(/U-private/)).not.toBeInTheDocument();
    const retry = await dialog.findByRole('button', { name: '同步成員狀態' });
    await waitFor(() => expect(retry).toBeEnabled());
    fireEvent.click(retry);
    expect(api.workspaceSyncMembers).toHaveBeenLastCalledWith('CASE-1', 8);
    expect(api.workspaceDetail).toHaveBeenCalledExactlyOnceWith('CASE-1', expect.any(Object));
  });

  it('跨頁查詢後原同步回執不污染新案件狀態或顯示舊案提示', async () => {
    const api = client();
    const before = { ...record, can_unbind: true };
    const other: LineOrderGroupWorkspaceRecord = { ...record, case_no: 'CASE-2', latest_event: null };
    vi.mocked(api.workspaceList).mockResolvedValueOnce(page([before])).mockResolvedValue(page([other]));
    let settle!: (value: typeof before & { unverified_count: number }) => void;
    vi.mocked(api.workspaceSyncMembers).mockReturnValue(new Promise(resolve => { settle = resolve; }));
    mount(api);
    fireEvent.click(await screen.findByRole('button', { name: '同步成員狀態' }));
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'CASE-2' } });
    await screen.findByText('CASE-2');
    await act(async () => settle({ ...before, unverified_count: 1 }));
    await screen.findByText('CASE-2');
    expect(screen.queryByText(/案件 CASE-1 已同步成員狀態/)).not.toBeInTheDocument();
    expect(screen.queryByText('CASE-1')).not.toBeInTheDocument();
    expect(api.workspaceSyncMembers).toHaveBeenCalledExactlyOnceWith('CASE-1', 6);
  });

  it('does not expose raw backend errors or treat failed reads as an empty group list', async () => {
    const api = client(); vi.mocked(api.workspaceList).mockRejectedValue(new LineOrderGroupQueryError('PRIVATE_DB_ERROR', 'raw U-sensitive C-group SQL failed', true));
    mount(api); await screen.findByRole('alert');
    expect(screen.queryByText(/PRIVATE_DB_ERROR|U-sensitive|SQL failed/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有案件群組綁定紀錄')).not.toBeInTheDocument();
    vi.mocked(api.workspaceList).mockResolvedValue(page([])); fireEvent.click(screen.getByRole('button', { name: '重試查詢' }));
    await screen.findByText('目前沒有案件群組綁定紀錄');
  });

  it('aborts old list and history requests and ignores their late responses', async () => {
    const api = client(); let resolveOld!: (value: ReturnType<typeof page>) => void;
    vi.mocked(api.workspaceList).mockReturnValueOnce(new Promise(resolve => { resolveOld = resolve; })).mockResolvedValue(page([{ ...record, case_no: 'CASE-2', latest_event: null }]));
    mount(api); await waitFor(() => expect(api.workspaceList).toHaveBeenCalledTimes(1));
    const oldSignal = vi.mocked(api.workspaceList).mock.calls[0][1]!.signal!;
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'CASE-2' } }); await screen.findByText('CASE-2');
    expect(oldSignal.aborted).toBe(true);
    await act(async () => resolveOld(page())); expect(screen.queryByText('CASE-1')).not.toBeInTheDocument();
    const events = { items: [event], page: 1, page_size: 25, total: 1, total_pages: 1 };
    let resolveHistory!: (value: typeof events) => void;
    vi.mocked(api.workspaceEvents).mockReturnValue(new Promise(resolve => { resolveHistory = resolve; }));
    fireEvent.click(screen.getByRole('button', { name: '查看案件 CASE-2 群組歷程' }));
    await waitFor(() => expect(api.workspaceEvents).toHaveBeenCalled());
    const signal = vi.mocked(api.workspaceEvents).mock.calls[0][2]!.signal!;
    fireEvent.click(screen.getByRole('button', { name: '關閉群組明細' })); expect(signal.aborted).toBe(true);
    await act(async () => resolveHistory(events)); expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('preserves the list summary when history fails and keeps separate history pagination', async () => {
    const api = client(); vi.mocked(api.workspaceEvents).mockRejectedValueOnce(new Error('provider raw detail')).mockResolvedValue({ items: [event], page: 1, page_size: 25, total: 26, total_pages: 2 });
    mount(api); await screen.findByText('CASE-1'); fireEvent.click(screen.getByRole('button', { name: '查看案件 CASE-1 群組歷程' }));
    const retry = await screen.findByRole('button', { name: '重試歷程' });
    expect(retry.closest('[role=alert]')).toHaveClass('ui-feedback-banner--error');
    expect(screen.getByText('已離開')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重試歷程' })); await screen.findByRole('button', { name: '下一頁群組事件' });
    vi.mocked(api.workspaceEvents).mockResolvedValue({ items: [{ ...event, event_key: 'binding:1', event_type: 'bound' }], page: 2, page_size: 25, total: 26, total_pages: 2 });
    fireEvent.click(screen.getByRole('button', { name: '下一頁群組事件' })); await screen.findByText('已綁定案件群組');
    expect(api.workspaceDetail).not.toHaveBeenCalled();
    expect(api.workspaceEvents).toHaveBeenLastCalledWith('CASE-1', { page: 2, pageSize: 25 }, expect.any(Object));
  });

  it('shows empty search recovery and never calls a write API', async () => {
    const api = client(); vi.mocked(api.workspaceList).mockResolvedValueOnce(page()).mockResolvedValueOnce(page([])).mockResolvedValue(page());
    const fetch = vi.spyOn(globalThis, 'fetch').mockRejectedValue(new Error('unexpected network'));
    mount(api); await screen.findByText('CASE-1'); fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'missing' } });
    await screen.findByText('沒有符合條件的群組'); fireEvent.click(screen.getByRole('button', { name: '清除條件' })); await screen.findByText('CASE-1');
    expect(screen.getByRole('searchbox')).toHaveValue(''); expect(fetch).not.toHaveBeenCalled();
  });

  it('操作欄使用同列案號與版本，解除後可查閱歷程，手動永久刪除後清單移除該案', async () => {
    const api = client();
    const other = { ...record, case_no: 'CASE-2', binding_version: 12, can_unbind: true };
    const otherReleased = { ...released, case_no: 'CASE-2', binding_version: 13 };
    vi.mocked(api.workspaceUnbind).mockResolvedValue(otherReleased);
    vi.mocked(api.workspaceList).mockResolvedValueOnce(page([record, other])).mockResolvedValueOnce(page([record, otherReleased])).mockResolvedValue(page());
    mount(api);
    const otherRow = within(await screen.findByRole('row', { name: /CASE-2/ }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(otherRow.queryByRole('button', { name: '永久刪除群組歷程' })).not.toBeInTheDocument();
    const unbind = otherRow.getByRole('button', { name: '解除群組綁定' });
    expect(unbind).toHaveAccessibleDescription(/失去本案小幫手權限.*歷程保留/);
    fireEvent.click(unbind);

    await screen.findByText('案件 CASE-2 已解除群組綁定，歷程已保留。');
    expect(api.workspaceUnbind).toHaveBeenCalledExactlyOnceWith('CASE-2', 12);
    expect(api.workspaceDeleteHistory).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole('button', { name: '查看案件 CASE-2 群組歷程' }));
    const dialog = screen.getByRole('dialog');
    await within(dialog).findByText('未設定 測試月嫂已離開群組');
    expect(api.workspaceEvents).toHaveBeenCalledExactlyOnceWith('CASE-2', { page: 1, pageSize: 25 }, expect.any(Object));
    fireEvent.click(within(dialog).getByRole('button', { name: '關閉群組明細' }));

    const releasedRow = within(screen.getByRole('row', { name: /CASE-2/ }));
    const deleteHistory = releasedRow.getByRole('button', { name: '永久刪除群組歷程' });
    expect(deleteHistory).toHaveAccessibleDescription(/刪除後無法復原.*案件與 LINE 對話保留/);
    fireEvent.click(deleteHistory);

    await screen.findByText('已永久刪除案件 CASE-2 的群組歷程。');
    expect(api.workspaceDeleteHistory).toHaveBeenCalledExactlyOnceWith('CASE-2', 13);
    await screen.findByRole('row', { name: /CASE-1/ });
    expect(screen.queryByRole('row', { name: /CASE-2/ })).not.toBeInTheDocument();
  });

  it('刪除請求進行中阻擋再送，版本衝突時重新讀回清單', async () => {
    const api = client();
    vi.mocked(api.workspaceList).mockResolvedValueOnce(page([released])).mockResolvedValue(page([{ ...record, binding_version: 8, can_unbind: true }]));
    let rejectDelete!: (error: Error) => void;
    vi.mocked(api.workspaceDeleteHistory).mockReturnValue(new Promise((_resolve, reject) => { rejectDelete = reject; }));
    mount(api);
    fireEvent.click(await screen.findByRole('button', { name: '永久刪除群組歷程' }));

    const pending = screen.getByRole('button', { name: '正在刪除群組歷程…' });
    expect(pending).toBeDisabled();
    fireEvent.click(pending);
    expect(api.workspaceDeleteHistory).toHaveBeenCalledTimes(1);
    await act(async () => rejectDelete(new LineOrderGroupQueryError('VERSION_CONFLICT', 'private detail', false, 409)));

    expect(await screen.findByRole('alert')).toHaveTextContent('群組綁定或歷程已變更');
    await screen.findByRole('button', { name: '解除群組綁定' });
    expect(screen.queryByRole('button', { name: '永久刪除群組歷程' })).not.toBeInTheDocument();
    expect(api.workspaceList).toHaveBeenCalledTimes(2);
    expect(api.workspaceDetail).not.toHaveBeenCalled();
    expect(api.workspaceDeleteHistory).toHaveBeenCalledTimes(1);
  });
});

describe('群組工作區 typed query', () => {
  function session() {
    sessionClient.setSession('isolated-group-token', { id: 7, username: 'reader', display_name: '群組查詢', role: 'system_admin', linked_line_user_id: null, capabilities: [], is_root: false, access_control_version: 1 });
  }
  const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200, headers: { 'Content-Type': 'application/json' } });
  afterEach(() => sessionClient.clearSession());

  it('only sends bounded GET requests with literal search to the new workspace routes', async () => {
    session(); const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(response(page())).mockResolvedValueOnce(response(record)).mockResolvedValueOnce(response({ items: [event], page: 1, page_size: 25, total: 1, total_pages: 1 }));
    await lineOrderGroupQueryClient.workspaceList({ search: 'CASE_%', status: 'attention' });
    await lineOrderGroupQueryClient.workspaceDetail('CASE-1');
    await lineOrderGroupQueryClient.workspaceEvents('CASE-1');
    const urls = fetch.mock.calls.map(([url]) => String(url));
    expect(urls[0]).toContain('/workspace/numbered?search=CASE_%25&status=attention');
    expect(urls.slice(1)).toEqual(['/api/v1/line/order-groups/workspace/CASE-1', '/api/v1/line/order-groups/workspace/CASE-1/events/numbered?page=1&page_size=25']);
    expect(fetch.mock.calls.every(([, options]) => options?.method === 'GET')).toBe(true);
  });

  it('rejects response identity or metadata drift and any unexpected provider identifiers', async () => {
    session(); const fetch = vi.spyOn(globalThis, 'fetch');
    fetch.mockResolvedValueOnce(response({ ...record, case_no: 'OTHER', latest_event: null }));
    await expect(lineOrderGroupQueryClient.workspaceDetail('CASE-1')).rejects.toMatchObject({ code: 'LINE_ORDER_GROUP_IDENTITY_MISMATCH' });
    fetch.mockResolvedValueOnce(response({ ...page(), total_pages: 2 }));
    await expect(lineOrderGroupQueryClient.workspaceList()).rejects.toMatchObject({ code: 'LINE_ORDER_GROUP_PAGE_MISMATCH' });
    fetch.mockResolvedValueOnce(response({ ...record, actor_id: 'raw-provider-id' }));
    await expect(lineOrderGroupQueryClient.workspaceDetail('CASE-1')).rejects.toMatchObject({ code: 'LINE_ORDER_GROUP_SCHEMA_MISMATCH' });
    fetch.mockResolvedValueOnce(response({ items: [{ ...event, case_no: 'OTHER' }], page: 1, page_size: 25, total: 1, total_pages: 1 }));
    await expect(lineOrderGroupQueryClient.workspaceEvents('CASE-1')).rejects.toMatchObject({ code: 'LINE_ORDER_GROUP_IDENTITY_MISMATCH' });
  });

  it('同步成員使用正確 POST 與版本；不接受錯案或 provider raw 欄位', async () => {
    session();
    const synced = { ...record, unverified_count: 1 };
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(response(synced))
      .mockResolvedValueOnce(response({ ...synced, case_no: 'OTHER', latest_event: null }))
      .mockResolvedValueOnce(response({ ...synced, line_user_id: 'raw-provider-id' }));
    await expect(lineOrderGroupQueryClient.workspaceSyncMembers('CASE-1', 6)).resolves.toEqual(synced);
    expect(fetch.mock.calls[0].slice(0, 1)).toEqual(['/api/v1/line/order-groups/workspace/CASE-1/sync-members']);
    expect(fetch.mock.calls[0][1]).toMatchObject({ method: 'POST', body: JSON.stringify({ expected_version: 6 }) });
    await expect(lineOrderGroupQueryClient.workspaceSyncMembers('CASE-1', 6)).rejects.toMatchObject({ code: 'LINE_ORDER_GROUP_IDENTITY_MISMATCH' });
    await expect(lineOrderGroupQueryClient.workspaceSyncMembers('CASE-1', 6)).rejects.toMatchObject({ code: 'LINE_ORDER_GROUP_SCHEMA_MISMATCH' });
    await expect(lineOrderGroupQueryClient.workspaceSyncMembers('CASE-1', -1)).rejects.toMatchObject({ code: 'LINE_ORDER_GROUP_VALIDATION' });
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it('writes only the selected case and displayed binding version', async () => {
    session();
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(response(released)).mockResolvedValueOnce(response({ deleted_events: 3 }));
    await expect(lineOrderGroupQueryClient.workspaceUnbind('CASE-1', 6)).resolves.toEqual(released);
    await expect(lineOrderGroupQueryClient.workspaceDeleteHistory('CASE-1', 7)).resolves.toEqual({ deleted_events: 3 });
    expect(fetch.mock.calls.map(([url, request]) => [url, request?.method, request?.body])).toEqual([
      ['/api/v1/line/order-groups/workspace/CASE-1/unbind', 'POST', JSON.stringify({ expected_version: 6 })],
      ['/api/v1/line/order-groups/workspace/CASE-1/delete-history', 'POST', JSON.stringify({ expected_version: 7 })],
    ]);
  });
});
