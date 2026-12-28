/**
 * File: line_rich_menu_query_flow.test.tsx
 * Description: 驗證 Rich Menu 草稿與發布工作來自 query client，並依 publication state 掛載合法 controls。
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { LineConfigurationQueryClient } from '../api/line_configuration/line_configuration_query_client';
import type { LineIdentityClient } from '../api/line_identity/line_identity_client';
import type { LineRichMenuDraftClient } from '../api/line_rich_menu_draft/line_rich_menu_draft_client';
import type { LineRichMenuPublicationClient } from '../api/line_rich_menu_publication/line_rich_menu_publication_client';
import { sessionClient } from '../api/auth/session_client';
import { RichMenuDraftSchema } from '../api/line_rich_menu_draft/line_rich_menu_draft_schemas';
import { UnsavedChangesProvider } from '../components/UnsavedChanges';
import { LineManagementPage, resolveRichMenuUri } from '../pages/LineManagementPage';
import { BINDING_PAGE_FIXTURE, BOUND_IDENTITY_FIXTURE } from './fixtures/line_identity/line_identity_contract_fixtures';
import { LINE_NOTIFICATION_RULES_CATALOG_FIXTURE, LINE_RICH_MENU_CONFIGURATION_FIXTURE, LINE_RICH_MENU_DRAFT_FIXTURE, LINE_RICH_MENU_EDITABLE_DRAFT_FIXTURE, LINE_RICH_MENU_PUBLICATION_FIXTURE, LINE_RICH_MENU_PUBLICATION_PAGE_FIXTURE } from './fixtures/line_configuration_query_fixtures';

type LineIdentityQueryClient = Pick<LineIdentityClient, 'listBindings' | 'getBinding'>;

function dependencies(): {
  identity: LineIdentityQueryClient;
  configuration: LineConfigurationQueryClient;
  richMenuDraft: LineRichMenuDraftClient;
} {
  return {
    identity: { listBindings: vi.fn().mockResolvedValue(BINDING_PAGE_FIXTURE), getBinding: vi.fn().mockResolvedValue(BOUND_IDENTITY_FIXTURE) },
    configuration: { getNotificationRules: vi.fn().mockResolvedValue(LINE_NOTIFICATION_RULES_CATALOG_FIXTURE), getRichMenuConfiguration: vi.fn().mockResolvedValue(LINE_RICH_MENU_CONFIGURATION_FIXTURE), listRichMenuPublications: vi.fn().mockResolvedValue(LINE_RICH_MENU_PUBLICATION_PAGE_FIXTURE), getRichMenuPublication: vi.fn().mockResolvedValue(LINE_RICH_MENU_PUBLICATION_FIXTURE) },
    richMenuDraft: { query: vi.fn().mockResolvedValue(LINE_RICH_MENU_DRAFT_FIXTURE), preview: vi.fn(), apply: vi.fn() },
  };
}

afterEach(() => {
  sessionClient.clearSession();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('LINE Rich Menu query 接線', () => {
  it('將 LIFF 草稿參數解析成開啟網址', () => {
    expect(resolveRichMenuUri('?target=staff_schedule')).toBe('/line-staff-schedule');
    expect(resolveRichMenuUri('?target=staff_payout')).toBe('/line-staff-payout');
    expect(resolveRichMenuUri('?target=staff_verification')).toBe('/line-staff-gateway');
    expect(resolveRichMenuUri('?target=staff_entry')).toBe('/line-staff-gateway');
    expect(resolveRichMenuUri('?target=staff_verification&direct=1')).toBe('/line-identity?target=staff_verification&direct=1');
    expect(resolveRichMenuUri('?target=order_tracking')).toBe('/line-mobile-admin?target=order_tracking');
    expect(resolveRichMenuUri('?target=dashboard')).toBe('/line-mobile-admin?target=dashboard');
    // Older published menu links now reach the retired-page guidance.
    expect(resolveRichMenuUri('?target=faq')).toBe('/line-identity?target=faq');
    expect(resolveRichMenuUri('?target=ai_assistant')).toBe('/line-identity?target=ai_assistant');
    expect(resolveRichMenuUri('?target=unknown')).toBe('/line-identity?target=unknown');
  });

  it('發布緊鄰儲存且一次提交，移除歷程入口；published 內容可建立下一版草稿', async () => {
    const fetchSpy = vi.fn().mockRejectedValue(new Error('unexpected network'));
    vi.stubGlobal('fetch', fetchSpy);
    const { identity, configuration, richMenuDraft } = dependencies();
    render(<LineManagementPage scope="interface" lineIdentity={identity} lineConfiguration={configuration} richMenuDraft={richMenuDraft} />);
    fireEvent.click(screen.getByRole('button', { name: '圖文選單' }));

    await waitFor(() => expect(screen.getAllByText('案件進度').length).toBeGreaterThan(0));
    expect(screen.queryByText('目前載入最多 100 筆。')).not.toBeInTheDocument();
    // Typed action data is revealed only by the phone preview or its editor.
    expect(screen.queryByText(/https?:\/\//)).not.toBeInTheDocument();

    fireEvent.click(await screen.findByRole('button', { name: '外觀與名稱' }));
    expect(screen.getByLabelText('選單名稱')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存草稿' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '按鈕設定' }));
    expect(screen.getByRole('button', { name: '儲存草稿' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '發布' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /準備發布至 LINE|確認發布至 LINE/ })).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '此版本已發布' })).toBeInTheDocument();
    expect(screen.getByText('若要再次發布，請先編輯並儲存，建立下一版草稿。')).toBeInTheDocument();
    expect(richMenuDraft.query).toHaveBeenCalledTimes(1);
    expect(configuration.getRichMenuConfiguration).not.toHaveBeenCalled();
    expect(configuration.listRichMenuPublications).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: '發布紀錄' })).not.toBeInTheDocument();
    expect(screen.queryByRole('navigation', { name: '圖文選單工作頁' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存草稿' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '發布至 LINE' })).not.toBeInTheDocument();
    expect(configuration.getRichMenuPublication).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: '重新發布' })).not.toBeInTheDocument();
    expect(screen.queryByText(/發布工作 ID|設定版本|紀錄 ID|伺服器狀態/)).not.toBeInTheDocument();
    expect(richMenuDraft.preview).not.toHaveBeenCalled();
    expect(richMenuDraft.apply).not.toHaveBeenCalled();
  });

  it.each(['wrong revision', 'query failed'] as const)('重新整理找不到已發布原版本時不重送：%s', async reason => {
    const { identity, configuration, richMenuDraft } = dependencies();
    const history = vi.mocked(configuration.listRichMenuPublications);
    if (reason === 'wrong revision') {
      history.mockResolvedValue({
        ...LINE_RICH_MENU_PUBLICATION_PAGE_FIXTURE,
        items: [{ ...LINE_RICH_MENU_PUBLICATION_FIXTURE, id: 74, configuration_revision: 9 }],
      });
    } else {
      history.mockRejectedValue(new Error('query failed'));
    }
    const publication: LineRichMenuPublicationClient = { preview: vi.fn(), publish: vi.fn(), retry: vi.fn() };
    render(<LineManagementPage scope="interface" lineIdentity={identity} lineConfiguration={configuration}
      richMenuDraft={richMenuDraft} richMenuPublication={publication} />);
    fireEvent.click(screen.getByRole('button', { name: '圖文選單' }));
    await screen.findByRole('heading', { name: '此版本已發布' });
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));

    expect(await screen.findByText('目前無法查詢發布結果。系統尚未重送發布工作，請按上方「重新整理」核對原發布工作。')).toBeVisible();
    expect(history).toHaveBeenCalledWith({ menuId: 'customer_menu', page: 1, pageSize: 1 });
    expect(configuration.getRichMenuPublication).not.toHaveBeenCalled();
    expect(publication.publish).not.toHaveBeenCalled();
    expect(publication.retry).not.toHaveBeenCalled();
  });

  it('processing exact lock 不掛載草稿或 provider mutation controls', async () => {
    const fetchSpy = vi.fn().mockRejectedValue(new Error('unexpected network'));
    vi.stubGlobal('fetch', fetchSpy);
    const dependenciesValue = dependencies();
    vi.mocked(dependenciesValue.richMenuDraft.query).mockResolvedValue(RichMenuDraftSchema.parse({
      ...LINE_RICH_MENU_DRAFT_FIXTURE,
      publication_locks: [{
        menu_definition_id: 'customer_menu',
        configuration_revision: 8,
        state: 'processing',
        readonly_reason: '此版本正在發布處理中，為避免變更已送出的內容，目前只能查看。',
      }],
    }));

    render(<LineManagementPage scope="interface" lineIdentity={dependenciesValue.identity} lineConfiguration={dependenciesValue.configuration} richMenuDraft={dependenciesValue.richMenuDraft} />);
    fireEvent.click(screen.getByRole('button', { name: '圖文選單' }));

    fireEvent.click(await screen.findByRole('button', { name: '外觀與名稱' }));
    expect((await screen.findAllByText('此版本正在發布處理中，為避免變更已送出的內容，目前只能查看。')).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole('button', { name: '按鈕設定' }));
    expect((await screen.findAllByText('此版本正在發布處理中，為避免變更已送出的內容，目前只能查看。')).length).toBeGreaterThan(0);
    expect(screen.queryByRole('button', { name: /檢查發布影響|預覽草稿變更|套用並回讀/ })).not.toBeInTheDocument();
    expect(dependenciesValue.richMenuDraft.preview).not.toHaveBeenCalled();
    expect(dependenciesValue.richMenuDraft.apply).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();

    expect(screen.queryByRole('button', { name: '發布至 LINE' })).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '發布處理中' })).toBeInTheDocument();
    expect(screen.getAllByText('此版本正在發布處理中，為避免變更已送出的內容，目前只能查看。').length).toBeGreaterThan(0);
  });

  it('重開後重新整理讀回同一版發布，只查詢不重新送出', async () => {
    const { identity, configuration, richMenuDraft } = dependencies();
    const current = { ...LINE_RICH_MENU_PUBLICATION_FIXTURE, id: 73,
      menu_definition_id: 'customer_menu', configuration_revision: 8, status: 'published' as const };
    vi.mocked(configuration.listRichMenuPublications).mockResolvedValue({
      ...LINE_RICH_MENU_PUBLICATION_PAGE_FIXTURE, items: [current],
    });
    vi.mocked(configuration.getRichMenuPublication).mockResolvedValue({
      ...current, step_receipts: [{ step: 'upload', acknowledged_at: '2026-11-01T00:00:00Z' }],
    });
    const publication: LineRichMenuPublicationClient = { preview: vi.fn(), publish: vi.fn(), retry: vi.fn() };
    render(<LineManagementPage scope="interface" lineIdentity={identity} lineConfiguration={configuration}
      richMenuDraft={richMenuDraft} richMenuPublication={publication} />);
    fireEvent.click(screen.getByRole('button', { name: '圖文選單' }));
    await screen.findByRole('heading', { name: '此版本已發布' });
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));
    expect(await screen.findByText(/發布編號：73.*upload/)).toBeVisible();
    expect(configuration.listRichMenuPublications).toHaveBeenCalledWith({ menuId: 'customer_menu', page: 1, pageSize: 1 });
    expect(configuration.getRichMenuPublication).toHaveBeenCalledWith(73);
    expect(publication.publish).not.toHaveBeenCalled();
    expect(publication.retry).not.toHaveBeenCalled();
  });

  it.each(['published', 'publish_retryable_failed'] as const)('排入後追蹤至 %s；可重試失敗留在發布狀態視窗處理', async (terminalStatus) => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected network')));
    sessionClient.setSession('root-session', {
      id: 7,
      username: 'root-session-test',
      display_name: '根管理員測試',
      role: 'system_admin',
      capabilities: ['line.menu.publish'],
      is_root: true,
      access_control_version: 1,
    });
    const dependenciesValue = dependencies();
    vi.mocked(dependenciesValue.richMenuDraft.query)
      .mockResolvedValueOnce(RichMenuDraftSchema.parse(LINE_RICH_MENU_EDITABLE_DRAFT_FIXTURE))
      .mockResolvedValue(RichMenuDraftSchema.parse(LINE_RICH_MENU_DRAFT_FIXTURE));
    vi.mocked(dependenciesValue.configuration.getRichMenuPublication)
      .mockResolvedValueOnce({
        ...LINE_RICH_MENU_PUBLICATION_FIXTURE,
        status: 'publishing',
      })
      .mockResolvedValue({ ...LINE_RICH_MENU_PUBLICATION_FIXTURE, status: terminalStatus });
    const publication: LineRichMenuPublicationClient = {
      preview: vi.fn().mockResolvedValue({
        preview_id: 51,
        config_revision: '8',
        config_fingerprint: '0123456789abcdef'.repeat(4),
      }),
      publish: vi.fn().mockResolvedValue({
        id: 19,
        menu_definition_id: 'customer_menu',
        configuration_revision: 8,
        status: 'queued',
      }),
      retry: vi.fn().mockResolvedValue({ id: 19, menu_definition_id: 'customer_menu', configuration_revision: 8, status: 'queued' }),
    };

    render(
      <LineManagementPage scope="interface"
        lineIdentity={dependenciesValue.identity}
        lineConfiguration={dependenciesValue.configuration}
        richMenuDraft={dependenciesValue.richMenuDraft}
        richMenuPublication={publication}
        richMenuPublicationPollIntervalMs={50}
      />
    );
    fireEvent.click(screen.getByRole('button', { name: '圖文選單' }));
    await screen.findByRole('button', { name: '發布至 LINE' });
    expect(publication.publish).not.toHaveBeenCalled();
    fireEvent.change(screen.getByRole('textbox', { name: '發布原因（選填）' }), {
      target: { value: '發布客戶選單新版' },
    });
    expect(screen.queryByRole('checkbox', { name: /同意排入發布序列/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '發布至 LINE' }));

    await waitFor(() => expect(dependenciesValue.configuration.getRichMenuPublication).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole('heading', { name: terminalStatus === 'published' ? '此版本已發布' : '發布未完成' }, { timeout: 4000 })).toBeInTheDocument();
    if (terminalStatus === 'publish_retryable_failed') {
      fireEvent.change(screen.getByRole('textbox', { name: '重試原因（選填）' }), { target: { value: '確認後重新排入' } });
      expect(screen.queryByRole('checkbox', { name: /我已確認此紀錄為發布可重試失敗/ })).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: '重試發布' }));
      await waitFor(() => expect(publication.retry).toHaveBeenCalledWith(19, expect.objectContaining({ reason: '確認後重新排入' }), expect.objectContaining({ signal: expect.any(AbortSignal) })));
      await screen.findByRole('heading', { name: '發布未完成' });
    }
    expect(screen.queryByText(/自動追蹤 LINE 發布結果/)).not.toBeInTheDocument();
  });
});


describe('Rich Menu shared draft persistence', () => {
  it.each([false, true])('asks in-line before discarding changed Rich Menu content (discard=%s)', async discard => {
    window.location.hash = '#line-management?tab=richmenu';
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected network')));
    const deps = dependencies();
    const original = RichMenuDraftSchema.parse(structuredClone(LINE_RICH_MENU_EDITABLE_DRAFT_FIXTURE));
    const changed = structuredClone(original);
    changed.revision += 1;
    changed.publication_locks = changed.publication_locks.map(lock => ({ ...lock, configuration_revision: changed.revision }));
    changed.definition.menus[0].appearance = { ...changed.definition.menus[0].appearance!, background_color: '#abcdef' };
    vi.mocked(deps.richMenuDraft.query).mockResolvedValueOnce(original).mockResolvedValue(changed);
    vi.mocked(deps.richMenuDraft.preview).mockRejectedValueOnce(new Error('Rich Menu 草稿版本已變更，請重新整理後再試。'));
    render(<LineManagementPage scope="interface" lineIdentity={deps.identity} lineConfiguration={deps.configuration} richMenuDraft={deps.richMenuDraft} />);
    fireEvent.change(await screen.findByLabelText('自訂選單底色'), { target: { value: '#123456' } });
    fireEvent.change(screen.getByLabelText('備註（選填）'), { target: { value: '保留備註' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存草稿' }));
    const alert = (await screen.findByText(/若其他人已修改選單/)).closest('[role=alert]') as HTMLElement;
    fireEvent.click(within(alert).getByRole('button', { name: '重新載入' }));
    await screen.findByText(/最新選單已被其他人修改/);
    expect(screen.getByRole('button', { name: '儲存草稿' })).toBeDisabled();
    expect(screen.getByLabelText('自訂選單底色')).toHaveValue('#123456');
    fireEvent.click(screen.getByRole('button', { name: discard ? '放棄變更並重新載入' : '保留原輸入' }));
    if (discard) {
      await screen.findByText('已重新載入最新選單。');
      expect(screen.getByLabelText('自訂選單底色')).toHaveValue('#abcdef');
      expect(screen.getByLabelText('備註（選填）')).toHaveValue('');
      expect(deps.richMenuDraft.query).toHaveBeenCalledTimes(3);
    } else {
      await screen.findByText(/已取消重新載入，原草稿仍保留/);
      expect(screen.getByLabelText('自訂選單底色')).toHaveValue('#123456');
      expect(screen.getByLabelText('備註（選填）')).toHaveValue('保留備註');
      expect(screen.getByRole('button', { name: '儲存草稿' })).toBeDisabled();
      expect(deps.richMenuDraft.query).toHaveBeenCalledTimes(2);
    }
    expect(deps.richMenuDraft.apply).not.toHaveBeenCalled();
  });

  it('re-queries a version conflict and retains a draft when the server definition was unchanged', async () => {
    window.location.hash = '#line-management?tab=richmenu';
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected network')));
    const deps = dependencies();
    const original = RichMenuDraftSchema.parse(structuredClone(LINE_RICH_MENU_EDITABLE_DRAFT_FIXTURE));
    const fresh = { ...original, revision: original.revision + 1, publication_locks: original.publication_locks.map(lock => ({ ...lock, configuration_revision: original.revision + 1 })) };
    vi.mocked(deps.richMenuDraft.query).mockResolvedValueOnce(original).mockResolvedValue(fresh);
    vi.mocked(deps.richMenuDraft.preview).mockRejectedValueOnce(new Error('Rich Menu 草稿版本已變更，請重新整理後再試。'));
    render(<LineManagementPage scope="interface" lineIdentity={deps.identity} lineConfiguration={deps.configuration} richMenuDraft={deps.richMenuDraft} />);
    fireEvent.change(await screen.findByLabelText('自訂選單底色'), { target: { value: '#123456' } });
    fireEvent.change(screen.getByLabelText('備註（選填）'), { target: { value: '保留備註' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存草稿' }));
    const alert = (await screen.findByText(/若其他人已修改選單/)).closest('[role=alert]') as HTMLElement;
    expect(alert).toHaveClass('inline-alert-row');
    expect(screen.getByRole('button', { name: '儲存草稿' })).toBeDisabled();
    fireEvent.click(within(alert).getByRole('button', { name: '重新載入' }));
    await screen.findByText('已重新載入，原輸入已保留。請再次確認儲存。');
    expect(deps.richMenuDraft.query).toHaveBeenCalledTimes(2);
    expect(deps.richMenuDraft.apply).not.toHaveBeenCalled();
    expect(screen.getByLabelText('自訂選單底色')).toHaveValue('#123456');
    expect(screen.getByLabelText('備註（選填）')).toHaveValue('保留備註');
    expect(screen.getByRole('button', { name: '儲存草稿' })).toBeEnabled();
  });

  it('keeps appearance and button edits across work pages, saves once, then reloads the persisted background after remount', async () => {
    window.location.hash = '#line-management?tab=richmenu';
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected network')));
    const deps = dependencies();
    let persisted = RichMenuDraftSchema.parse(structuredClone(LINE_RICH_MENU_EDITABLE_DRAFT_FIXTURE));
    persisted = RichMenuDraftSchema.parse({ ...persisted, definition: { ...persisted.definition, menus: [
      ...persisted.definition.menus,
      { ...persisted.definition.menus[0], id: 'staff_menu', name: '月嫂選單', audience_role: 'staff', set_as_default: false },
    ] }, publication_locks: [...persisted.publication_locks, { menu_definition_id: 'staff_menu', configuration_revision: persisted.revision, state: 'editable', readonly_reason: null }] });
    const publication: LineRichMenuPublicationClient = { preview: vi.fn(), publish: vi.fn(), retry: vi.fn() };
    vi.mocked(deps.richMenuDraft.query).mockImplementation(async () => structuredClone(persisted));
    vi.mocked(deps.richMenuDraft.preview).mockImplementation(async request => ({ before_revision: persisted.revision, resulting_revision: persisted.revision + 1, normalized_definition: request.definition, preview_fingerprint: 'a'.repeat(64) }));
    vi.mocked(deps.richMenuDraft.apply).mockImplementation(async request => {
      persisted = { ...persisted, revision: persisted.revision + 1, definition: request.definition, publication_locks: persisted.publication_locks.map(lock => ({ ...lock, configuration_revision: persisted.revision + 1, state: 'editable', readonly_reason: null })) };
      return { receipt: { outcome: 'created', committed_revision: persisted.revision, receipt_reference: 'shared-draft-save' }, readback: structuredClone(persisted) };
    });
    const page = () => <LineManagementPage scope="interface" lineIdentity={deps.identity} lineConfiguration={deps.configuration} richMenuDraft={deps.richMenuDraft} richMenuPublication={publication} />;
    const mounted = render(page());
    const color = await screen.findByLabelText('自訂選單底色');
    expect(screen.queryByLabelText('按鈕顯示名稱')).not.toBeInTheDocument();
    fireEvent.change(color, { target: { value: '#123456' } });
    fireEvent.click(screen.getByRole('button', { name: '月嫂' }));
    fireEvent.click(screen.getByRole('button', { name: '客戶' }));
    expect(screen.getByLabelText('自訂選單底色')).toHaveValue('#123456');
    fireEvent.click(screen.getByRole('button', { name: '按鈕設定' }));
    fireEvent.change(screen.getByLabelText('按鈕顯示名稱'), { target: { value: '查詢服務進度' } });
    expect(screen.queryByRole('button', { name: '發布至 LINE' })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '檢查發布影響' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '外觀與名稱' }));
    expect(screen.getByLabelText('自訂選單底色')).toHaveValue('#123456');
    fireEvent.change(screen.getByLabelText('備註（選填）'), { target: { value: '確認背景色及按鈕名稱' } });
    expect(screen.queryByRole('checkbox', { name: /我確認儲存此草稿/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '儲存草稿' }));
    await screen.findByText('草稿已儲存並重新載入；尚未發布至 LINE。');
    expect(deps.richMenuDraft.apply).toHaveBeenCalledTimes(1);
    expect(deps.richMenuDraft.query).toHaveBeenCalledTimes(2);
    expect(persisted.definition.menus[0].appearance?.background_color).toBe('#123456');
    expect(persisted.definition.menus[0].buttons[0].label).toBe('查詢服務進度');
    expect(persisted.definition.menus[0].buttons[0].action).toEqual(LINE_RICH_MENU_EDITABLE_DRAFT_FIXTURE.definition.menus[0].buttons[0].action);
    expect(publication.publish).not.toHaveBeenCalled();
    mounted.unmount(); render(page());
    expect(await screen.findByLabelText('自訂選單底色')).toHaveValue('#123456');
    fireEvent.click(screen.getByRole('button', { name: '按鈕設定' }));
    expect(screen.getByLabelText('按鈕顯示名稱')).toHaveValue('查詢服務進度');
  });
  it('a failed fresh readback keeps publication blocked even after local edits are discarded, until a fresh Query succeeds', async () => {
    window.location.hash = '#line-management?tab=richmenu';
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('unexpected network')));
    const deps = dependencies();
    const initial = RichMenuDraftSchema.parse(structuredClone(LINE_RICH_MENU_EDITABLE_DRAFT_FIXTURE));
    vi.mocked(deps.richMenuDraft.query).mockResolvedValue(initial);
    vi.mocked(deps.richMenuDraft.preview).mockImplementation(async request => ({ before_revision: 8, resulting_revision: 9, normalized_definition: request.definition, preview_fingerprint: 'a'.repeat(64) }));
    vi.mocked(deps.richMenuDraft.apply).mockResolvedValue({ receipt: { outcome: 'created', committed_revision: 9, receipt_reference: 'readback-mismatch' }, readback: { ...initial, revision: 9 } });
    render(<LineManagementPage scope="interface" lineIdentity={deps.identity} lineConfiguration={deps.configuration} richMenuDraft={deps.richMenuDraft} />);
    fireEvent.change(await screen.findByLabelText('自訂選單底色'), { target: { value: '#123456' } });
    fireEvent.change(screen.getByLabelText('備註（選填）'), { target: { value: '驗證讀回衝突' } });
    expect(screen.queryByRole('checkbox', { name: /我確認儲存此草稿/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '儲存草稿' }));
    await screen.findAllByText(/重新載入的內容不同/);
    fireEvent.click(screen.getByRole('button', { name: '取消修改' }));
    expect(screen.queryByRole('button', { name: '發布至 LINE' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '檢查發布影響' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));
    await screen.findByRole('button', { name: '發布至 LINE' });
    expect(screen.getByRole('button', { name: '發布至 LINE' })).toBeInTheDocument();
  });

});

describe('FLS-H04 · 圖文選單草稿與唯讀角色', () => {
  it('guards the dirty draft before entering a processing role without locking a clean refresh afterwards', async () => {
    window.location.hash = '#line-interface?tab=richmenu';
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('no network')));
    const deps = dependencies();
    const initial = LINE_RICH_MENU_EDITABLE_DRAFT_FIXTURE;
    const draft = RichMenuDraftSchema.parse({ ...initial, definition: { ...initial.definition, menus: [
      ...initial.definition.menus,
      { ...initial.definition.menus[0], id: 'staff_menu', audience_role: 'staff', name: '處理中選單', set_as_default: false },
    ] }, publication_locks: [...initial.publication_locks, {
      menu_definition_id: 'staff_menu', configuration_revision: initial.revision, state: 'processing', readonly_reason: '唯讀處理中',
    }] });
    vi.mocked(deps.richMenuDraft.query).mockResolvedValue(draft);
    render(<UnsavedChangesProvider><LineManagementPage scope="interface" lineIdentity={deps.identity} lineConfiguration={deps.configuration} richMenuDraft={deps.richMenuDraft} /></UnsavedChangesProvider>);
    const color = await screen.findByLabelText('自訂選單底色');
    const original = (color as HTMLInputElement).value;
    const refresh = () => screen.getByRole('button', { name: '重新整理' });
    fireEvent.change(color, { target: { value: '#135790' } });
    expect(refresh()).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '月嫂' }));
    const dialog = await screen.findByRole('dialog', { name: '尚有未儲存的變更' });
    fireEvent.click(within(dialog).getByRole('button', { name: '繼續編輯' }));
    expect(color).toHaveValue('#135790');
    expect(screen.getByRole('button', { name: '客戶' })).toHaveAttribute('aria-pressed', 'true');
    fireEvent.click(screen.getByRole('button', { name: '月嫂' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '捨棄變更並離開' }));
    await screen.findByText('發布處理中，選單暫時唯讀');
    expect(screen.queryByRole('button', { name: '儲存草稿' })).not.toBeInTheDocument();
    expect(refresh()).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '客戶' }));
    expect(screen.getByLabelText('自訂選單底色')).toHaveValue(original);
    expect(deps.richMenuDraft.apply).not.toHaveBeenCalled();
  });
});

it('FLS-M02 and L03: preserves form deep links, clears only form parameters on leaving and guards a changed guidance alias', async () => {
  window.history.replaceState(null, '', '#line-interface?tab=liff&role=client&q=synthetic-search&preserve=1');
  const entry = { alias: '測試綁定', route_key: 'admin_binding', tier: 'identity', source_identity: 'test-guidance', revision: 1 };
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith('/line/ai-events/catalog') && !init?.method) return Response.json({ data: { revision: 1, entries: [entry] } });
    if (String(input).endsWith('/aliases') && init?.method === 'PUT') {
      expect(JSON.parse(String(init.body))).toEqual({ aliases: ['測試綁定', '追加測試指令'] });
      return Response.json({ data: { revision: 2, entries: [entry, { ...entry, alias: '追加測試指令', revision: 2 }] } });
    }
    throw new Error('unexpected network in isolated test');
  });
  vi.stubGlobal('fetch', fetch);
  const deps = dependencies();
  render(<UnsavedChangesProvider><LineManagementPage scope="interface" lineIdentity={deps.identity} lineConfiguration={deps.configuration} richMenuDraft={deps.richMenuDraft} /></UnsavedChangesProvider>);
  expect(await screen.findByPlaceholderText('搜尋名稱或用途')).toHaveValue('synthetic-search');
  fireEvent.click(screen.getByRole('button', { name: '引導動作' }));
  await screen.findByRole('heading', { name: '測試綁定' });
  const params = new URLSearchParams(window.location.hash.split('?')[1]);
  expect(params.get('tab')).toBe('guidance');
  expect(params.get('role')).toBeNull();
  expect(params.get('q')).toBeNull();
  expect(params.get('preserve')).toBe('1');
  fireEvent.click(screen.getByRole('button', { name: '編輯指令' }));
  const alias = screen.getByPlaceholderText(/輸入新觸發指令/);
  fireEvent.change(alias, { target: { value: '追加測試指令' } });
  fireEvent.click(screen.getByRole('button', { name: '新增指令' }));
  fireEvent.click(screen.getByRole('button', { name: '表單' }));
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '繼續編輯' }));
  expect(screen.getByRole('button', { name: '移除 追加測試指令' })).toBeVisible();
  expect(fetch.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(0);
  fireEvent.click(screen.getByRole('button', { name: '表單' }));
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '儲存變更並離開' }));
  expect(await screen.findByPlaceholderText('搜尋名稱或用途')).toHaveValue('');
  expect(fetch.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
});
