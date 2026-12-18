/**
 * File: line_management_page_real_data.test.tsx
 * Description: 驗證 LINE 管理頁以 typed client 呈現工作分頁與遮罩身分，且不把未知資料偽裝為零。
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { LineIdentityClient } from '../api/line_identity/line_identity_client';
import { sessionClient } from '../api/auth/session_client';
import { lineDeliveryQueryClient } from '../api/line_delivery/line_delivery_query_client';
import { lineOrderGroupQueryClient } from '../api/line_order_groups/line_order_group_query_client';
import type { LineConfigurationQueryClient } from '../api/line_configuration/line_configuration_query_client';
import type { LineRichMenuDraftClient } from '../api/line_rich_menu_draft/line_rich_menu_draft_client';
import { LineManagementPage } from '../pages/LineManagementPage';
import {
  BINDING_PAGE_FIXTURE,
  BOUND_IDENTITY_FIXTURE,
  REVOCATION_PREVIEW_FIXTURE,
  REVOCATION_REQUEST_FIXTURE,
} from './fixtures/line_identity/line_identity_contract_fixtures';
import {
  LINE_NOTIFICATION_RULES_CATALOG_FIXTURE,
  LINE_RICH_MENU_CONFIGURATION_FIXTURE,
  LINE_RICH_MENU_PUBLICATION_FIXTURE,
} from './fixtures/line_configuration_query_fixtures';

function clients(): { identity: Pick<LineIdentityClient, 'listBindings' | 'getBinding' | 'previewRevocation' | 'applyRevocation'> } {
  return {
    identity: {
      listBindings: vi.fn().mockResolvedValue(BINDING_PAGE_FIXTURE),
      getBinding: vi.fn().mockResolvedValue(BOUND_IDENTITY_FIXTURE),
      previewRevocation: vi.fn().mockResolvedValue(REVOCATION_PREVIEW_FIXTURE),
      applyRevocation: vi.fn().mockResolvedValue(REVOCATION_REQUEST_FIXTURE),
    },
  };
}

afterEach(() => vi.restoreAllMocks());

describe('LINE 管理頁真實資料呈現', () => {
  it('切到身分頁才查詢清單，解除確認只顯示姓名與身分', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected network')));
    const { identity } = clients();
    render(<LineManagementPage lineIdentity={identity} />);
    fireEvent.click(screen.getByRole('button', { name: '身分與授權' }));
    await screen.findByText(BOUND_IDENTITY_FIXTURE.subject_name);
    expect(screen.queryByText(BOUND_IDENTITY_FIXTURE.line_user_id)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '解除綁定' }));
    const dialog = await screen.findByRole('dialog', { name: '是否確認解除綁定？' });
    expect(within(dialog).getByText(BOUND_IDENTITY_FIXTURE.subject_name)).toBeInTheDocument();
    expect(within(dialog).getByText('客戶')).toBeInTheDocument();
    expect(dialog.textContent).not.toContain(BOUND_IDENTITY_FIXTURE.line_user_id);
    expect(screen.queryByText(REVOCATION_PREVIEW_FIXTURE.provider_menu_id ?? '')).not.toBeInTheDocument();
    expect(identity.listBindings).toHaveBeenCalledTimes(1);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('清單保留解除進度，移除以當頁假裝全域統計的角色 KPI', async () => {
    const { identity } = clients();
    const revoked = { ...BOUND_IDENTITY_FIXTURE, line_user_id: 'U-history', subject_type: 'staff' as const, subject_name: '已解除月嫂', status: 'revoked' as const, revocation_status: 'manual_completed' as const };
    vi.mocked(identity.listBindings).mockResolvedValue({ items: [BOUND_IDENTITY_FIXTURE, revoked], total: 2, page: 1, page_size: 25 });
    render(<LineManagementPage lineIdentity={identity} />);
    fireEvent.click(screen.getByRole('button', { name: '身分與授權' }));
    await screen.findByText('已解除月嫂');
    expect(document.querySelector('.line-kpi-grid')).toBeNull();
    expect(screen.getByText('訪客選單待修復')).toBeInTheDocument();
  });

  it('篩選後以正確的 LINE 與角色查詢解除預覽，不因索引錯位操作他人資料', async () => {
    const { identity } = clients();
    const staffLineUserId = 'Ustaff567890abcdef1234567890abcdef';
    const staff = { ...BOUND_IDENTITY_FIXTURE, line_user_id: staffLineUserId, subject_type: 'staff' as const, subject_name: '測試月嫂乙' };
    vi.mocked(identity.listBindings).mockImplementation(async query => ({ items: query?.subject_type === 'staff' ? [staff] : [BOUND_IDENTITY_FIXTURE, staff], total: query?.subject_type === 'staff' ? 1 : 2, page: 1, page_size: 25 }));
    vi.mocked(identity.previewRevocation).mockResolvedValue({ ...REVOCATION_PREVIEW_FIXTURE, binding: staff, blockers: ['line_identity_revocation_in_progress'] });
    render(<LineManagementPage lineIdentity={identity} />);
    fireEvent.click(screen.getByRole('button', { name: '身分與授權' }));
    await waitFor(() => expect(identity.listBindings).toHaveBeenLastCalledWith(expect.objectContaining({ subject_type: 'staff' }), expect.any(Object)));
    const roleGroup = screen.getByRole('group', { name: '身分分類' });
    fireEvent.click(within(roleGroup).getByRole('button', { name: /客戶/ }));
    await waitFor(() => expect(identity.listBindings).toHaveBeenLastCalledWith(expect.objectContaining({ subject_type: 'customer' }), expect.any(Object)));
    await screen.findByText(BOUND_IDENTITY_FIXTURE.subject_name);
    fireEvent.click(within(roleGroup).getByRole('button', { name: /月嫂/ }));
    await waitFor(() => expect(identity.listBindings).toHaveBeenLastCalledWith(expect.objectContaining({ subject_type: 'staff' }), expect.any(Object)));
    const row = await screen.findByRole('row', { name: /測試月嫂乙/ });
    fireEvent.click(within(row).getByRole('button', { name: '解除綁定' }));
    const dialog = await screen.findByRole('dialog', { name: '是否確認解除綁定？' });
    fireEvent.click(within(dialog).getByRole('button', { name: '確認解除綁定' }));
    await waitFor(() => expect(identity.previewRevocation).toHaveBeenCalledWith(staffLineUserId, expect.objectContaining({ subjectType: 'staff' })));
    expect(identity.applyRevocation).not.toHaveBeenCalled();
    expect(document.body.textContent).not.toContain(staffLineUserId);
  });

  it('案件群組依 server metadata 翻到第 2 頁並鎖定末頁', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected network')));
    const { identity } = clients();
    vi.spyOn(lineOrderGroupQueryClient, 'workspaceList').mockImplementation(async (query) => ({
      items: [{
        case_no: query?.page === 2 ? 'CASE-26' : 'CASE-1',
        status: 'active',
        binding_version: 1,
        can_unbind: false,
        can_delete_history: false,
        customer_name: '測試客戶',
        bound_at: null,
        last_invitation_at: null,
        members: [],
        latest_event: null,
      }],
      page: query?.page ?? 1,
      page_size: query?.pageSize ?? 25,
      total: 26,
      total_pages: 2,
    }));

    render(<LineManagementPage lineIdentity={identity} />);
    fireEvent.click(screen.getByRole('button', { name: '案件群組' }));

    await screen.findByText('CASE-1');
    expect(lineOrderGroupQueryClient.workspaceList).toHaveBeenLastCalledWith(
      { page: 1, pageSize: 25, search: undefined, status: undefined },
      expect.any(Object),
    );
    fireEvent.click(screen.getByRole('button', { name: '下一頁案件群組' }));
    await screen.findByText('CASE-26');
    expect(lineOrderGroupQueryClient.workspaceList).toHaveBeenLastCalledWith(
      { page: 2, pageSize: 25, search: undefined, status: undefined },
      expect.any(Object),
    );
    expect(screen.getByRole('button', { name: '下一頁案件群組' })).toBeDisabled();
  });

  it('通知頁不再查詢或顯示歡迎詞，舊發送連結不再查詢獨立發送紀錄', async () => {
    window.history.replaceState(null, '', '#line-management?tab=push_queue&notice=delivery');
    const { identity } = clients();
    const delivery = { ...lineDeliveryQueryClient, summary: vi.fn(), list: vi.fn(), detail: vi.fn() };
    const lineConfiguration = {
      getNotificationRules: vi.fn(async () => LINE_NOTIFICATION_RULES_CATALOG_FIXTURE),
      getRichMenuConfiguration: vi.fn(), listRichMenuPublications: vi.fn(), getRichMenuPublication: vi.fn(),
    };
    const notificationTemplateClient = {
      get: vi.fn(async (ruleId: string) => ({ rule_id: ruleId, template_id: 'deposit_template', name: '訂金通知', content: '正式通知內容', revision: 1, variables: [], sample_preview: '正式通知內容' })),
      update: vi.fn(),
    };
    render(<LineManagementPage scope="notifications" lineIdentity={identity} lineConfiguration={lineConfiguration} delivery={delivery} notificationTemplateClient={notificationTemplateClient} />);
    fireEvent.change(screen.getByRole('searchbox', { name: '搜尋通知名稱或內容' }), { target: { value: '訂金通知' } });
    await screen.findByRole('button', { name: '編輯訂金通知內容' });
    expect(screen.queryByRole('button', { name: '編輯新好友歡迎訊息內容' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '發送佇列與歷程' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Onboarding 訊息' })).not.toBeInTheDocument();
    expect(delivery.summary).not.toHaveBeenCalled(); expect(delivery.list).not.toHaveBeenCalled(); expect(delivery.detail).not.toHaveBeenCalled();
    expect(window.location.hash).not.toContain('notice=');
    window.history.replaceState(null, '', '/');
  });

  it('離開通知頁會取消內容查詢，晚到結果不開啟編輯頁', async () => {
    const { identity } = clients();
    const lineConfiguration = {
      getNotificationRules: vi.fn(() => new Promise<never>(() => {})),
      getRichMenuConfiguration: vi.fn(), listRichMenuPublications: vi.fn(), getRichMenuPublication: vi.fn(),
    };
    const page = render(<LineManagementPage scope="notifications" lineIdentity={identity} lineConfiguration={lineConfiguration} />);
    fireEvent.click(screen.getByRole('button', { name: '通知與發送' }));
    await waitFor(() => expect(lineConfiguration.getNotificationRules).toHaveBeenCalled());
    const options = vi.mocked(lineConfiguration.getNotificationRules).mock.calls[0] as unknown as [{ signal: AbortSignal }];
    expect(screen.queryByRole('button', { name: '寄送與異常' })).not.toBeInTheDocument();
    page.unmount();
    expect(options[0].signal.aborted).toBe(true);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('圖文選單直接進入編輯，移除發布紀錄入口並停止清單查詢', async () => {
    vi.spyOn(sessionClient, 'getUser').mockReturnValue(null);
    const { identity } = clients();
    const listRichMenuPublications = vi.fn();
    const lineConfiguration: LineConfigurationQueryClient = {
      getNotificationRules: vi.fn(async () => LINE_NOTIFICATION_RULES_CATALOG_FIXTURE),
      getRichMenuConfiguration: vi.fn(async () => LINE_RICH_MENU_CONFIGURATION_FIXTURE),
      listRichMenuPublications,
      getRichMenuPublication: vi.fn(async () => LINE_RICH_MENU_PUBLICATION_FIXTURE),
    };
    const richMenuDraft: LineRichMenuDraftClient = {
      query: vi.fn(async () => ({
        kind: 'rich_menus' as const,
        revision: 1,
        definition: LINE_RICH_MENU_CONFIGURATION_FIXTURE.definition as any,
        publication_locks: LINE_RICH_MENU_CONFIGURATION_FIXTURE.definition.menus.map((menu) => ({
          menu_definition_id: menu.id,
          configuration_revision: 1,
          state: 'editable' as const,
          readonly_reason: null,
        })),
      })),
      preview: vi.fn(),
      apply: vi.fn(),
    };

    render(
      <LineManagementPage
        scope="interface"
        lineIdentity={identity}
        lineConfiguration={lineConfiguration}
        richMenuDraft={richMenuDraft}
      />
    );
    fireEvent.click(screen.getByRole('button', { name: '圖文選單' }));
    await screen.findByRole('button', { name: '外觀與名稱' });
    expect(screen.queryByRole('button', { name: '發布紀錄' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '編輯選單' })).not.toBeInTheDocument();
    expect(screen.queryByRole('navigation', { name: '圖文選單工作頁' })).not.toBeInTheDocument();
    expect(listRichMenuPublications).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '發布至 LINE' })).toBeDisabled();
    expect(screen.getByText(/請先登入/)).toBeInTheDocument();
  });
});
