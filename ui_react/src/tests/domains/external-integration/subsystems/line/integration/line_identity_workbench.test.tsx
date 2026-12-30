/** Verify the approved identity workspace against real typed query/command boundaries. */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { LineIdentityWorkbench } from '../../../../../../components/LineIdentityWorkbench';
import { LineIdentityClientError } from '../../../../../../api/line_identity/line_identity_errors';
import { BOUND_IDENTITY_FIXTURE as binding, REVOCATION_PREVIEW_FIXTURE, REVOCATION_REQUEST_FIXTURE } from '../../../../../fixtures/line_identity/line_identity_contract_fixtures';
import type { LineIdentityBindingView } from '../../../../../../api/line_identity/line_identity_schemas';
import { lineIdentityClient } from '../../../../../../api/line_identity/line_identity_client';
import { sessionClient } from '../../../../../../api/auth/session_client';
import { transport } from '../../../../../../api/shared/transport';

const summary = { pending_total: 3, staff_pending: 0, rebind_pending: 2, processed_today: 1, stale_pending: 0, stale_hours: 24 };
const review = { request_id: 71, review_type: 'client_rebind' as const, status: 'pending' as const, version: 3, subject_type: 'customer' as const, subject_reference: '7', assigned_admin_id: null, due_at: null, line_user_id: 'U-request-private-new', current_line_user_id: 'U-request-private-old', display_name: '審核對象甲', subject_display_reference: 'ORD-071', decision_reason: null, reviewed_by_actor_id: null, reviewed_at: null, created_at: '2026-10-15T02:00:00Z' };
const staff: LineIdentityBindingView = { ...binding, subject_type: 'staff', subject_reference: '8', subject_name: '同帳號月嫂' };
const candidate = { subject_type: 'customer' as const, subject_reference: '9', subject_name: '更正客戶乙', subject_display_reference: 'ORD-009', current_line_user_id: null };
const paired = { orders: [{ case_no: 'ORD-086', client_id: 86, client_name: '邱珮瑜', client_phone: '0912345382', start_date: null, status: '待派案' }], provisional_registrations: [{ registration_id: 81, name: '邱佩瑜', phone: '0912345382', line_user_id: 'U-pair-private', client_id: null, submitted_at: '2026-10-15T02:00:00Z' }] };
function client(items = [binding]) {
  return {
    listBindings: vi.fn().mockResolvedValue({ items, total: items.length, page: 1, page_size: 25 }),
    getBinding: vi.fn().mockResolvedValue(binding), getReviewSummary: vi.fn().mockResolvedValue(summary),
    listReplacementCandidates: vi.fn().mockResolvedValue({ items: [candidate], total: 1, page: 1, page_size: 25 }),
    previewReplacement: vi.fn().mockResolvedValue({ binding, target_subject_reference: '9', target_subject_name: candidate.subject_name, blockers: [] }),
    applyReplacement: vi.fn().mockResolvedValue({ ...binding, subject_reference: '9', subject_name: candidate.subject_name, version: 8 }),
    previewRevocation: vi.fn().mockResolvedValue(REVOCATION_PREVIEW_FIXTURE), applyRevocation: vi.fn().mockResolvedValue(REVOCATION_REQUEST_FIXTURE), retryRevocation: vi.fn().mockResolvedValue(REVOCATION_REQUEST_FIXTURE),
    listReviews: vi.fn().mockResolvedValue({ items: [review], page: 1, page_size: 25, total: 1 }), getReview: vi.fn().mockResolvedValue(review),
    previewReviewDecision: vi.fn().mockResolvedValue({ request_id: 71, decision: 'approve', before_status: 'pending', after_status: 'approved', expected_version: 3, resulting_version: 4, subject_type: 'customer', subject_reference: '7', line_user_id: review.line_user_id, preview_fingerprint: 'private-preview-fingerprint' }),
    applyReviewDecision: vi.fn().mockResolvedValue({ ...review, status: 'approved', version: 4, outcome: 'created', receipt_identity: 'private-receipt' }),
    listUnboundCandidates: vi.fn().mockResolvedValue(paired), pairProvisionalRegistration: vi.fn().mockResolvedValue({ case_no: 'ORD-086', client_id: 86, client_name: '邱珮瑜', line_user_id: 'U-pair-private', status: 'bound' }),
  };
}
async function openRevocation() {
  fireEvent.click(await screen.findByRole('button', { name: '解除綁定' }));
  return screen.findByRole('dialog', { name: '是否確認解除綁定？' });
}
async function confirmReason(label: string, reason: string) { fireEvent.change(screen.getByRole('textbox', { name: label }), { target: { value: reason } }); fireEvent.click(screen.getByRole('button', { name: '提交審核決定' })); expect(screen.queryByRole('checkbox')).not.toBeInTheDocument(); }
afterEach(() => { vi.restoreAllMocks(); window.history.replaceState(null, '', '/'); });

describe('身分與授權精簡工作區', () => {
  it('LINE 名稱顯示於綁定清單與詳情，取不到時不顯示錯誤', async () => {
    const named = { ...binding, line_display_name: '客戶 LINE 暱稱' };
    const missing = { ...staff, line_display_name: null };
    render(<LineIdentityWorkbench client={client([named, missing])} />);

    const namedRow = await screen.findByRole('row', { name: /客戶 LINE 暱稱/ });
    expect(within(namedRow).getByText('LINE：客戶 LINE 暱稱')).toBeInTheDocument();
    const missingRow = screen.getByRole('row', { name: /同帳號月嫂/ });
    expect(within(missingRow).queryByText(/LINE：/)).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    fireEvent.click(within(namedRow).getByRole('button', { name: '解除綁定' }));
    const detail = await screen.findByRole('dialog', { name: '是否確認解除綁定？' });
    expect(within(detail).getByText('LINE 名稱')).toBeInTheDocument();
    expect(within(detail).getByText('客戶 LINE 暱稱')).toBeInTheDocument();
  });

  it('把同步操作放在狀態欄，解除中與已停用列都可永久刪除', async () => {
    const revoked = { ...staff, status: 'revoked' as const };
    const pending = { ...staff, line_user_id: 'U-pending', subject_name: '解除中月嫂', status: 'revocation_pending' as const };
    const api = {
      ...client([binding, revoked, pending]),
      resyncMenu: vi.fn(),
      deleteRevokedBinding: vi.fn().mockResolvedValue(undefined),
    };
    render(<LineIdentityWorkbench client={api} />);
    const sync = await screen.findByRole('button', { name: '重新同步選單' });
    expect(sync.closest('td')).toHaveAttribute('data-label', '狀態');
    expect(screen.getAllByRole('button', { name: '刪除停用資料' })).toHaveLength(2);
    const row = screen.getByRole('row', { name: /解除中月嫂/ });
    const button = within(row).getByRole('button', { name: '刪除停用資料' });
    fireEvent.click(button);
    const dialog = await screen.findByRole('dialog', { name: '永久刪除停用綁定資料？' });
    expect(api.deleteRevokedBinding).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: '永久刪除' }));
    await screen.findByText('已永久刪除停用綁定資料。');
    expect(api.deleteRevokedBinding).toHaveBeenCalledExactlyOnceWith(
      pending.line_user_id,
      { expected_version: pending.version, expected_updated_at: pending.updated_at, idempotency_key: expect.any(String) },
      expect.objectContaining({ subjectType: 'staff' }),
    );
  });

  it.each([
    ['active', '已加入官方帳號好友'],
    ['blocked', '已封鎖官方帳號'],
    ['unknown', '好友狀態尚未確認'],
    [undefined, '好友狀態尚未確認'],
  ] as const)('分別呈現好友狀態 %s，必要時保留舊 API 相容', async (friend_status, label) => {
    render(<LineIdentityWorkbench client={client([{ ...binding, friend_status }])} />);
    const row = await screen.findByRole('row', { name: new RegExp(binding.subject_name) });
    expect(within(row).getByText(label)).toBeInTheDocument();
    expect(within(row).getByText('已綁定')).toBeInTheDocument();
  });

  it('未能接觸用戶的同步失敗提供加好友或解除封鎖引導，且仍可手動重試', async () => {
    const unreachable: LineIdentityBindingView = {
      ...binding,
      friend_status: 'blocked',
      rich_menu_sync_status: 'failed',
      rich_menu_sync_error_code: 'rich_menu_binding_user_not_reachable',
    };
    const pending = { ...unreachable, rich_menu_sync_status: 'pending' as const, rich_menu_sync_error_code: null };
    const api = { ...client([unreachable]), resyncMenu: vi.fn().mockResolvedValue(pending) };
    api.listBindings.mockResolvedValueOnce({ items: [unreachable], total: 1, page: 1, page_size: 25 })
      .mockResolvedValue({ items: [pending], total: 1, page: 1, page_size: 25 });
    render(<LineIdentityWorkbench client={api} />);
    const row = await screen.findByRole('row', { name: new RegExp(binding.subject_name) });
    expect(within(row).getByText('已封鎖官方帳號')).toBeInTheDocument();
    expect(within(row).getByText(/可能尚未加入官方帳號好友或已封鎖/)).toBeInTheDocument();
    expect(within(row).getByText(/加入好友或解除封鎖後將自動同步/)).toBeInTheDocument();
    const retry = within(row).getByRole('button', { name: '重新同步選單' });
    expect(retry).toBeEnabled();
    fireEvent.click(retry);
    // The command response can be rendered before the subsequent list reload clears the row.
    await waitFor(() => {
      expect(api.listBindings.mock.calls.length).toBeGreaterThanOrEqual(2);
      const refreshedRow = screen.getByRole('row', { name: new RegExp(binding.subject_name) });
      expect(within(refreshedRow).getByText('選單同步中')).toBeVisible();
      const refreshedRetry = within(refreshedRow).getByRole('button', { name: '重新同步選單' });
      expect(refreshedRetry).toBeVisible();
      expect(refreshedRetry).toBeDisabled();
    });
    expect(api.resyncMenu).toHaveBeenCalledTimes(1);
  });

  it('一般讀回不一致不可誤判用戶封鎖或未加好友', async () => {
    const mismatch: LineIdentityBindingView = {
      ...binding,
      friend_status: 'active',
      rich_menu_sync_status: 'failed',
      rich_menu_sync_error_code: 'rich_menu_binding_readback_mismatch',
    };
    const api = { ...client([mismatch]), resyncMenu: vi.fn() };
    render(<LineIdentityWorkbench client={api} />);
    const row = await screen.findByRole('row', { name: new RegExp(binding.subject_name) });
    expect(within(row).getByText('已加入官方帳號好友')).toBeInTheDocument();
    expect(within(row).getByText(/選單設定與 LINE 讀回結果不一致/)).toBeInTheDocument();
    expect(within(row).queryByText(/可能尚未加入官方帳號好友或已封鎖/)).not.toBeInTheDocument();
    expect(within(row).getByRole('button', { name: '重新同步選單' })).toBeEnabled();
  });

  it('既有角色限定 API 解碼 friend_status，不鬆動嚴格 schema', async () => {
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('test-session');
    const view = { ...binding, friend_status: 'blocked' as const };
    const page = { items: [view], total: 1, page: 1, page_size: 25 };
    const get = vi.spyOn(transport, 'get')
      .mockResolvedValueOnce({ success: true, data: page, message: 'ok', error: null })
      .mockResolvedValueOnce({ success: true, data: { ...page, items: [{ ...view, friend_status: 'invalid' }] }, message: 'ok', error: null });
    await expect(lineIdentityClient.listBindings({ subject_type: 'customer' })).resolves.toEqual(page);
    expect(get).toHaveBeenCalledWith(
      '/api/v1/line/identity-bindings',
      expect.objectContaining({ params: expect.objectContaining({ subject_type: 'customer' }) }),
    );
    await expect(lineIdentityClient.listBindings({ subject_type: 'customer' })).rejects.toBeInstanceOf(LineIdentityClientError);
  });

  it('對選單未切換的客戶排入單筆同步，並停用處理中的按鈕', async () => {
    const failed = { ...binding, rich_menu_sync_status: 'failed' as const };
    const pending = { ...binding, rich_menu_sync_status: 'pending' as const };
    const api = { ...client([failed]), resyncMenu: vi.fn().mockResolvedValue(pending) };
    api.listBindings.mockResolvedValueOnce({ items: [failed], total: 1, page: 1, page_size: 25 })
      .mockResolvedValue({ items: [pending], total: 1, page: 1, page_size: 25 });
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(await screen.findByRole('button', { name: '重新同步選單' }));
    await waitFor(() => {
      expect(api.listBindings.mock.calls.length).toBeGreaterThanOrEqual(2);
      const refreshedRow = screen.getByRole('row', { name: new RegExp(binding.subject_name) });
      expect(within(refreshedRow).getByText('選單同步中')).toBeVisible();
      expect(within(refreshedRow).getByRole('button', { name: '重新同步選單' })).toBeDisabled();
    });
    expect(api.resyncMenu).toHaveBeenCalledExactlyOnceWith(
      binding.line_user_id,
      { expected_version: binding.version, idempotency_key: expect.any(String) },
      expect.objectContaining({ subjectType: 'customer' }),
    );
    expect(screen.queryByText('選單已同步')).toBeNull();
  });

  it.each([
    ['synced', null, '選單已同步'],
    ['failed', 'line_http_401', '選單同步失敗（LINE 憑證無效）'],
  ] as const)('自動讀回選單同步的 %s 結果後停止查詢', async (status, errorCode, label) => {
    const pending = { ...binding, rich_menu_sync_status: 'pending' as const };
    const terminal = { ...binding, rich_menu_sync_status: status, rich_menu_sync_error_code: errorCode };
    const api = { ...client([binding]), resyncMenu: vi.fn().mockResolvedValue(pending) };
    api.listBindings
      .mockResolvedValueOnce({ items: [binding], total: 1, page: 1, page_size: 25 })
      .mockResolvedValueOnce({ items: [pending], total: 1, page: 1, page_size: 25 })
      .mockRejectedValueOnce(new Error('temporary list failure'))
      .mockResolvedValue({ items: [terminal], total: 1, page: 1, page_size: 25 });

    vi.useFakeTimers();
    try {
      render(<LineIdentityWorkbench client={api} />);
      await act(async () => { await vi.advanceTimersByTimeAsync(150); });
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: '重新同步選單' })); });
      await act(async () => { await vi.advanceTimersByTimeAsync(150); });
      expect(screen.getByText('選單同步中')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '重新同步選單' })).toBeDisabled();

      await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
      expect(screen.getByText('選單同步中')).toBeInTheDocument();
      expect(screen.getByRole('alert')).toHaveTextContent('目前無法完成這項操作');

      await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
      expect(screen.getByText(label)).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '重新同步選單' })).toBeEnabled();
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();

      await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
      expect(api.listBindings).toHaveBeenCalledTimes(4);
      expect(api.resyncMenu).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('重新同步送到單筆角色限定的 API 並解碼受理狀態', async () => {
    const pending = { ...binding, rich_menu_sync_status: 'pending' as const };
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('test-session');
    const post = vi.spyOn(transport, 'post').mockResolvedValue({ success: true, data: pending, message: 'ok', error: null });
    const payload = { expected_version: binding.version, idempotency_key: 'test-resync' };
    await expect(lineIdentityClient.resyncMenu(binding.line_user_id, payload, { subjectType: 'customer' }))
      .resolves.toEqual(pending);
    expect(post).toHaveBeenCalledExactlyOnceWith(
      `/api/v1/line/identity-bindings/${binding.line_user_id}/menu/resync`,
      payload,
      expect.objectContaining({ params: { subject_type: 'customer' } }),
    );
  });

  it.each([
    ['pending', null, '選單同步中'],
    ['synced', null, '選單已同步'],
    ['failed', 'line_http_401', '選單同步失敗（LINE 憑證無效）'],
    ['unverified', null, '選單同步未確認'],
  ] as const)('分別顯示已綁定及選單 %s', async (status, errorCode, label) => {
    const api = client();
    api.listBindings.mockResolvedValue({
      items: [{ ...binding, rich_menu_sync_status: status, rich_menu_sync_error_code: errorCode }],
      total: 1, page: 1, page_size: 25,
    });
    render(<LineIdentityWorkbench client={api} />);
    const row = await screen.findByRole('row', { name: new RegExp(binding.subject_name) });
    expect(within(row).getByText('已綁定')).toBeInTheDocument();
    expect(within(row).getByText(label)).toBeInTheDocument();
    if (status !== 'synced') expect(within(row).queryByText('選單已同步')).toBeNull();
  });

  it('三分頁只掛載目前任務，主清單不顯示原始 LINE ID、KPI 或操作表單', async () => {
    const api = client(); render(<LineIdentityWorkbench client={api} />); await screen.findByText(binding.subject_name);
    expect(screen.getAllByRole('tab')).toHaveLength(3); expect(screen.getAllByRole('columnheader')).toHaveLength(5);
    expect(document.querySelector('.line-kpi-grid')).toBeNull(); expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain(binding.line_user_id); expect(api.listReviews).not.toHaveBeenCalled(); expect(api.listUnboundCandidates).not.toHaveBeenCalled(); expect(api.previewRevocation).not.toHaveBeenCalled();
  });
  it('搜尋及分頁交給 server，回傳資料不再以遮罩 ID 二次過濾', async () => {
    const api = client(); api.listBindings.mockImplementation(async query => ({ items: [binding], total: 26, page: query.page, page_size: 25 }));
    render(<LineIdentityWorkbench client={api} />); await screen.findByText(binding.subject_name);
    fireEvent.click(screen.getByRole('button', { name: '下一頁' })); await screen.findByText('第 2／2 頁，共 26 筆');
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'ORD-071' } });
    await waitFor(() => expect(api.listBindings).toHaveBeenLastCalledWith(expect.objectContaining({ search: 'ORD-071', page: 1 }), expect.any(Object)));
    await screen.findByText(binding.subject_name);
  });
  it('客戶列提供更正入口，清單不預先載入候選或開啟明細抽屜', async () => {
    const api = client([binding, staff]);
    render(<LineIdentityWorkbench client={api} />);
    await screen.findByText(staff.subject_name, { exact: false });
    expect(screen.getAllByRole('button', { name: '更正綁定對象' })).toHaveLength(1);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(api.getBinding).not.toHaveBeenCalled();
    expect(api.listReplacementCandidates).not.toHaveBeenCalled();
  });
  it('選定目標後先預覽，確認才按 customer role 提交並回讀', async () => {
    const api = client([binding, staff]);
    const changed = { ...binding, subject_reference: '9', subject_name: candidate.subject_name, version: 8 };
    api.getBinding.mockResolvedValue(changed);
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(await screen.findByRole('button', { name: '更正綁定對象' }));
    const dialog = await screen.findByRole('dialog', { name: '更正綁定對象' });
    fireEvent.click(await within(dialog).findByRole('button', { name: '選擇更正客戶乙 ORD-009' }));
    await within(dialog).findByRole('button', { name: '確認轉移綁定' });
    expect(within(dialog).getByText('ORD-009')).toBeInTheDocument();
    expect(api.applyReplacement).not.toHaveBeenCalled();
    expect(api.previewReplacement).toHaveBeenCalledWith(binding.line_user_id, '9', expect.objectContaining({ subjectType: 'customer' }));
    fireEvent.click(within(dialog).getByRole('button', { name: '確認轉移綁定' }));
    await screen.findByText('綁定對象已更正，並已重新查詢確認。');
    expect(api.applyReplacement).toHaveBeenCalledWith(binding.line_user_id, expect.objectContaining({ expected_version: 7, target_subject_reference: '9', reason: '' }), expect.objectContaining({ subjectType: 'customer' }));
    expect(api.getBinding).toHaveBeenCalledWith(binding.line_user_id, expect.objectContaining({ subjectType: 'customer' }));
    expect(document.body.textContent).not.toContain(binding.line_user_id);
  });
  it('預覽目標已有綁定時阻擋提交', async () => {
    const api = client();
    api.previewReplacement.mockResolvedValue({ binding, target_subject_reference: '9', target_subject_name: candidate.subject_name, blockers: ['line_identity_replacement_subject_already_bound'] });
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(await screen.findByRole('button', { name: '更正綁定對象' }));
    fireEvent.click(await screen.findByRole('button', { name: '選擇更正客戶乙 ORD-009' }));
    expect(await screen.findByRole('button', { name: '確認轉移綁定' })).toBeDisabled();
    expect(api.applyReplacement).not.toHaveBeenCalled();
  });
  it('Apply 版本衝突顯示重新查詢提示，不回報轉移成功', async () => {
    const api = client();
    api.applyReplacement.mockRejectedValue(new LineIdentityClientError('CONFLICT', 'stale'));
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(await screen.findByRole('button', { name: '更正綁定對象' }));
    fireEvent.click(await screen.findByRole('button', { name: '選擇更正客戶乙 ORD-009' }));
    fireEvent.click(await screen.findByRole('button', { name: '確認轉移綁定' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('資料已變更，請重新查詢後再次確認。');
    expect(screen.queryByText('綁定對象已更正，並已重新查詢確認。')).not.toBeInTheDocument();
    expect(api.applyReplacement).toHaveBeenCalledTimes(1);
    expect(api.getBinding).not.toHaveBeenCalled();
  });
  it('轉移回應結果不明時只回讀，不再次送出 Apply', async () => {
    const api = client();
    api.applyReplacement.mockRejectedValue(new LineIdentityClientError('TIMEOUT', 'unknown', { outcomeUnknown: true }));
    api.getBinding.mockResolvedValue({ ...binding, subject_reference: '9', version: 8 });
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(await screen.findByRole('button', { name: '更正綁定對象' }));
    fireEvent.click(await screen.findByRole('button', { name: '選擇更正客戶乙 ORD-009' }));
    fireEvent.click(await screen.findByRole('button', { name: '確認轉移綁定' }));
    fireEvent.click(await screen.findByRole('button', { name: '重新查詢綁定結果' }));
    await screen.findByText('綁定對象已更正，並已重新查詢確認。');
    expect(api.applyReplacement).toHaveBeenCalledTimes(1);
  });
  it('解除綁定在置中確認前零寫入，確認後只操作該身分且不需原因', async () => {
    const api = client();
    const pending: LineIdentityBindingView = { ...binding, status: 'revocation_pending', version: 8, revocation_status: 'pending_menu_reset', revocation_request_id: 901 };
    api.getBinding.mockResolvedValue(pending);
    api.listBindings.mockResolvedValueOnce({ items: [binding], total: 1, page: 1, page_size: 25 })
      .mockResolvedValue({ items: [pending], total: 1, page: 1, page_size: 25 });
    render(<LineIdentityWorkbench client={api} />);
    const dialog = await openRevocation();
    expect(within(dialog).getByText(binding.subject_name)).toBeInTheDocument();
    expect(within(dialog).getByText('客戶')).toBeInTheDocument();
    expect(within(dialog).queryByRole('textbox')).not.toBeInTheDocument();
    expect(api.applyRevocation).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }));
    expect(api.applyRevocation).not.toHaveBeenCalled();
    const reopened = await openRevocation();
    fireEvent.click(within(reopened).getByRole('button', { name: '確認解除綁定' }));
    await waitFor(() => expect(api.applyRevocation).toHaveBeenCalledWith(binding.line_user_id, expect.objectContaining({ expected_version: 7, reason: '' }), expect.objectContaining({ subjectType: 'customer' })));
    await waitFor(() => expect(screen.getByText('訪客選單回復中')).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: '修復訪客選單' })).not.toBeInTheDocument();
  });
  it('解除結果不明時先回讀，禁止重複提交', async () => {
    const api = client(); api.applyRevocation.mockRejectedValue(new LineIdentityClientError('TIMEOUT', 'private provider error', { outcomeUnknown: true }));
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(within(await openRevocation()).getByRole('button', { name: '確認解除綁定' }));
    await screen.findByRole('alert');
    expect(screen.getByRole('button', { name: '解除綁定' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '重新查詢綁定狀態' })).toBeEnabled();
    expect(document.body.textContent).not.toContain('private provider error');
  });
  it('OPS-B2-H01：未知解除只鎖原角色，刷新與一次 404 不解鎖，晚到正式狀態不重送', async () => {
    const api = client([binding, staff]);
    const completed: LineIdentityBindingView = { ...binding, status: 'revocation_pending', version: 8, revocation_status: 'pending_menu_reset', revocation_request_id: 901 };
    api.applyRevocation.mockRejectedValue(new LineIdentityClientError('TIMEOUT', 'test', { status: 503, outcomeUnknown: true }));
    api.getBinding.mockResolvedValueOnce(binding)
      .mockRejectedValueOnce(new LineIdentityClientError('NOT_FOUND', 'test', { status: 404 }))
      .mockImplementationOnce(async () => {
        api.listBindings.mockResolvedValue({ items: [completed, staff], total: 2, page: 1, page_size: 25 });
        return completed;
      });
    render(<LineIdentityWorkbench client={api} />);
    const original = async () => within(await screen.findByRole('row', { name: /測試客戶甲/ })).getByRole('button', { name: '解除綁定' });
    fireEvent.click(await original());
    fireEvent.click(within(await screen.findByRole('dialog', { name: '是否確認解除綁定？' })).getByRole('button', { name: '確認解除綁定' }));
    const read = () => screen.getByRole('button', { name: '重新查詢綁定狀態' });
    await screen.findByRole('alert');
    expect(await original()).toBeDisabled();
    expect(within(screen.getByRole('row', { name: /同帳號月嫂/ })).getByRole('button', { name: '解除綁定' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));
    expect(await original()).toBeDisabled();
    for (let count = 1; count <= 2; count++) {
      fireEvent.click(read());
      await waitFor(() => expect(api.getBinding).toHaveBeenCalledTimes(count));
      expect(await original()).toBeDisabled();
    }
    fireEvent.click(read());
    await screen.findByText('訪客選單回復中');
    expect(screen.queryByRole('button', { name: '重新查詢綁定狀態' })).not.toBeInTheDocument();
    expect(api.applyRevocation).toHaveBeenCalledTimes(1);
  });

  it('OPS-B2-H02：未知審核可退出再重開，原版本不能重新寫，終態到達只顯示正式結果', async () => {
    const api = { ...client(), deletePendingReview: vi.fn() };
    api.applyReviewDecision.mockRejectedValue(new LineIdentityClientError('TIMEOUT', 'test', { status: 503, outcomeUnknown: true }));
    api.getReview.mockResolvedValueOnce(review).mockResolvedValueOnce(review).mockResolvedValue({ ...review, status: 'approved', version: 4 });
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(screen.getByRole('tab', { name: /待審核/ }));
    const open = () => screen.findByRole('button', { name: '審核審核對象甲的綁定申請' });
    fireEvent.click(await open());
    fireEvent.click(await screen.findByRole('radio', { name: '核准' }));
    await confirmReason('審核原因（選填）', '已核對');
    fireEvent.click(await screen.findByRole('button', { name: '重新查詢審核結果' }));
    await screen.findByText(/目前仍無法確認這筆審核/);
    expect(screen.queryByRole('button', { name: '提交審核決定' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '關閉審核明細' }));
    expect(screen.queryByRole('button', { name: '刪除審核對象甲的待審核申請' })).not.toBeInTheDocument();
    fireEvent.click(await open());
    await screen.findByText('已核准');
    expect(api.applyReviewDecision).toHaveBeenCalledTimes(1);
    expect(api.deletePendingReview).not.toHaveBeenCalled();
  });

  it('失敗列直接修復訪客選單，不開啟抽屜或要求原因', async () => {
    const failed: LineIdentityBindingView = { ...binding, status: 'revocation_pending', version: 8, revocation_status: 'menu_reset_failed', revocation_request_id: 901 };
    const api = client([failed]); api.getBinding.mockResolvedValue(failed);
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(await screen.findByRole('button', { name: '修復訪客選單' }));
    await waitFor(() => expect(api.retryRevocation).toHaveBeenCalledWith(901, { reason: '' }, expect.objectContaining({ subjectType: 'customer' })));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(api.applyRevocation).not.toHaveBeenCalled();
  });
  it('由網址開啟指定審核一次，重新渲染時保留已填內容', async () => {
    window.history.replaceState(null, '', '/#line-management?identity=reviews&review=71');
    const api = client();
    const { rerender } = render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(await screen.findByRole('radio', { name: '核准' }));
    fireEvent.change(screen.getByRole('textbox', { name: '審核原因（選填）' }), {
      target: { value: '資料已核對' },
    });

    rerender(<LineIdentityWorkbench client={{ ...api }} />);

    expect(api.getReview).toHaveBeenCalledExactlyOnceWith(71, expect.objectContaining({
      signal: expect.anything(),
    }));
    expect(screen.getByRole('radio', { name: '核准' })).toBeChecked();
    expect(screen.getByRole('textbox', { name: '審核原因（選填）' })).toHaveValue('資料已核對');
  });

  it('待審核不預選核准，通過正式 Preview／Apply 後自動查回審核結果', async () => {
    const api = client(); api.getReview.mockResolvedValueOnce(review).mockResolvedValue({ ...review, status: 'approved', version: 4 });
    render(<LineIdentityWorkbench client={api} />); fireEvent.click(screen.getByRole('tab', { name: /待審核/ }));
    const filter = within(screen.getByRole('combobox', { name: '篩選審核類型' }));
    expect(filter.queryByRole('option', { name: '月嫂身分驗證' })).not.toBeInTheDocument();
    expect(filter.getByRole('option', { name: '客戶重新綁定' })).toBeInTheDocument();
    expect(filter.getByRole('option', { name: '內部人員綁定' })).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: '審核審核對象甲的綁定申請' }));
    await screen.findByRole('radio', { name: '核准' }); expect(screen.getByRole('radio', { name: '核准' })).not.toBeChecked(); expect(screen.getByRole('button', { name: '提交審核決定' })).toBeDisabled();
    fireEvent.click(screen.getByRole('radio', { name: '核准' })); await confirmReason('審核原因（選填）', '已核對原帳號與新申請'); expect(screen.queryByRole('checkbox')).not.toBeInTheDocument(); expect(screen.queryByRole('button', { name: '確認核准' })).not.toBeInTheDocument();
    await screen.findByText('已核准'); expect(api.getReview).toHaveBeenCalledTimes(2); expect(api.applyReviewDecision).toHaveBeenCalledWith(71, 'approve', expect.objectContaining({ expected_version: 3, preview_fingerprint: 'private-preview-fingerprint' }), expect.any(Object));
    expect(document.body.textContent).not.toContain('private-preview-fingerprint'); expect(document.body.textContent).not.toContain(review.line_user_id);
  });
  it('先選登記再選訂單，一次提交配對並沿用原 writer 與差異資訊', async () => {
    const api = client(); api.listUnboundCandidates.mockResolvedValueOnce(paired).mockResolvedValue({ ...paired, provisional_registrations: [] });
    render(<LineIdentityWorkbench client={api} />); fireEvent.click(screen.getByRole('tab', { name: '待配對' })); fireEvent.click(await screen.findByRole('button', { name: '為邱佩瑜尋找對應訂單' }));
    fireEvent.click(await screen.findByRole('button', { name: '選擇邱珮瑜的訂單' })); expect(screen.getByText(/兩側姓名有差異/)).toBeInTheDocument(); expect(screen.getByRole('button', { name: '配對並綁定' })).toBeEnabled(); expect(api.pairProvisionalRegistration).not.toHaveBeenCalled();
    fireEvent.change(screen.getByRole('textbox', { name: '配對原因（選填）' }), { target: { value: '已核對姓名用字差異' } }); expect(screen.queryByRole('checkbox')).not.toBeInTheDocument(); fireEvent.click(screen.getByRole('button', { name: '配對並綁定' }));
    await screen.findByText('目前沒有待配對登記'); expect(api.pairProvisionalRegistration).toHaveBeenCalledWith(expect.objectContaining({ provisional_registration_id: 81, target_case_no: 'ORD-086', reason: '已核對姓名用字差異' }), expect.any(Object)); expect(document.body.textContent).not.toContain('0912345382');
  });
  it('確認後刪除待審核申請，重新讀取清單', async () => {
    const api = { ...client(), deletePendingReview: vi.fn().mockResolvedValue(undefined) };
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(screen.getByRole('tab', { name: /待審核/ }));
    fireEvent.click(await screen.findByRole('button', { name: '刪除審核對象甲的待審核申請' }));
    expect(api.deletePendingReview).not.toHaveBeenCalled();
    api.listReviews.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 25, pending_total: 0 });
    fireEvent.click(screen.getByRole('button', { name: '永久刪除' }));
    await screen.findByText('目前沒有待審核申請');
    expect(api.deletePendingReview).toHaveBeenCalledWith(71, { expected_version: 3, idempotency_key: expect.any(String) });
    expect(api.applyReviewDecision).not.toHaveBeenCalled();
  });
  it('確認後刪除待配對登記，重新讀取清單', async () => {
    const api = { ...client(), deletePendingPairing: vi.fn().mockResolvedValue(undefined) };
    api.listUnboundCandidates
      .mockResolvedValueOnce({ ...paired, provisional_registrations: [{ ...paired.provisional_registrations[0], version: 2 }] })
      .mockResolvedValue({ ...paired, provisional_registrations: [] });
    render(<LineIdentityWorkbench client={api} />);
    fireEvent.click(screen.getByRole('tab', { name: '待配對' }));
    fireEvent.click(await screen.findByRole('button', { name: '刪除邱佩瑜的待配對登記' }));
    expect(api.deletePendingPairing).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '永久刪除' }));
    await screen.findByText('目前沒有待配對登記');
    expect(api.deletePendingPairing).toHaveBeenCalledWith(81, { expected_version: 2, idempotency_key: expect.any(String) });
    expect(api.pairProvisionalRegistration).not.toHaveBeenCalled();
  });
  it('loading 或錯誤不偽裝成零筆；合法空清單有明確狀態', async () => {
    const api = client(); api.listBindings.mockRejectedValueOnce(new Error('private SQL')).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 25 });
    render(<LineIdentityWorkbench client={api} />); expect(screen.getByRole('status')).toHaveTextContent('正在載入'); await screen.findByRole('alert'); expect(screen.queryByText('目前沒有身分綁定紀錄')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新整理' })); await screen.findByText('目前沒有身分綁定紀錄'); expect(document.body.textContent).not.toContain('private SQL');
  });
  it('鍵盤可切換工作分頁', async () => {
    render(<LineIdentityWorkbench client={client()} />); const tab = screen.getByRole('tab', { name: '身分綁定' }); tab.focus(); fireEvent.keyDown(tab, { key: 'ArrowRight' }); expect(screen.getByRole('tab', { name: /待審核/ })).toHaveFocus(); expect(screen.getByRole('tab', { name: /待審核/ })).toHaveAttribute('aria-selected', 'true'); await screen.findByText(review.display_name);
  });
});

it('typed client 將角色參數送到實際明細與 mutation 路徑，候選查詢維持 GET', async () => {
  vi.spyOn(sessionClient, 'getToken').mockReturnValue('test-session');
  const envelope = (data: unknown) => ({ success: true, message: 'ok', data, error: null });
  const get = vi.spyOn(transport, 'get').mockResolvedValue(envelope(binding));
  await lineIdentityClient.getBinding(binding.line_user_id, { subjectType: 'customer' }); expect(get).toHaveBeenLastCalledWith(expect.any(String), expect.objectContaining({ params: { subject_type: 'customer' } }));
  const post = vi.spyOn(transport, 'post').mockResolvedValue(envelope(REVOCATION_PREVIEW_FIXTURE)); await lineIdentityClient.previewRevocation(binding.line_user_id, { subjectType: 'customer' }); expect(post).toHaveBeenLastCalledWith(expect.any(String), undefined, expect.objectContaining({ params: { subject_type: 'customer' } }));
  post.mockResolvedValue(envelope(REVOCATION_REQUEST_FIXTURE)); await lineIdentityClient.applyRevocation(binding.line_user_id, { expected_version: 7, reason: '確認解除', idempotency_key: 'test-key', correlation_id: 'test-correlation' }, { subjectType: 'customer' }); expect(post).toHaveBeenLastCalledWith(expect.stringContaining('/revocation/apply'), expect.objectContaining({ expected_version: 7 }), expect.objectContaining({ params: { subject_type: 'customer' } }));
  get.mockResolvedValue(envelope({ items: [candidate], total: 1, page: 1, page_size: 25 })); await lineIdentityClient.listReplacementCandidates!({ subject_type: 'customer', search: '客戶' }); expect(get).toHaveBeenLastCalledWith('/api/v1/line/identity-bindings/replacement-candidates', expect.objectContaining({ params: { subject_type: 'customer', search: '客戶' } }));
});

it('逾時的 pending 選單同步顯示選單同步逾時並解鎖重新同步按鈕，不再持續輪詢', async () => {
  const stalePending = { ...binding, rich_menu_sync_status: 'pending' as const, rich_menu_sync_stale: true };
  const freshPending = { ...binding, rich_menu_sync_status: 'pending' as const, rich_menu_sync_stale: false };
  const api = {
    ...client([stalePending]),
    resyncMenu: vi.fn().mockResolvedValue(freshPending),
  };

  vi.useFakeTimers();
  try {
    render(<LineIdentityWorkbench client={api} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(150); });
    expect(screen.getByText('選單同步逾時')).toBeInTheDocument();
    const resyncButton = screen.getByRole('button', { name: '重新同步選單' });
    expect(resyncButton).toBeEnabled();

    await act(async () => { await vi.advanceTimersByTimeAsync(4500); });
    expect(api.listBindings).toHaveBeenCalledTimes(1);

    await act(async () => { fireEvent.click(resyncButton); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.resyncMenu).toHaveBeenCalledExactlyOnceWith(
      binding.line_user_id,
      { expected_version: binding.version, idempotency_key: expect.any(String) },
      expect.objectContaining({ subjectType: 'customer' }),
    );
    expect(screen.getByText('選單同步已受理。')).toBeInTheDocument();
  } finally {
    vi.useRealTimers();
  }
});

it('預設選中月嫂膠囊並僅顯示 3 顆角色膠囊，且不渲染全部角色／狀態分類／檢視切換', async () => {
  const api = {
    ...client([staff]),
    listBindings: vi.fn().mockResolvedValue({
      items: [staff],
      total: 1,
      page: 1,
      page_size: 25,
      role_counts: { staff: 4, customer: 9, admin: 2 },
    }),
  };
  render(<LineIdentityWorkbench client={api} />);
  await screen.findByText(/同帳號月嫂/);

  const group = screen.getByRole('group', { name: '身分分類' });
  const pills = within(group).getAllByRole('button');
  expect(pills).toHaveLength(3);
  expect(pills.map(pill => pill.textContent)).toEqual(['月嫂4', '客戶9', '內部人員2']);
  expect(pills[0]).toHaveAttribute('aria-pressed', 'true');
  expect(pills[1]).toHaveAttribute('aria-pressed', 'false');
  expect(pills[2]).toHaveAttribute('aria-pressed', 'false');

  expect(screen.queryByRole('combobox', { name: '篩選身分角色' })).not.toBeInTheDocument();
  expect(screen.queryByText(/全部角色|全部身分/)).not.toBeInTheDocument();
  expect(screen.queryByText(/全部狀態|依角色分組|依狀態分組/)).not.toBeInTheDocument();

  await waitFor(() => expect(api.listBindings).toHaveBeenLastCalledWith(
    expect.objectContaining({ subject_type: 'staff', sort: 'updated_desc', page: 1 }),
    expect.any(Object),
  ));
});

it('排序下拉與表頭點擊雙向同步，且切換角色／排序／搜尋均重置分頁為 1', async () => {
  const api = client([staff]);
  api.listBindings.mockImplementation(async (query) => ({
    items: [query?.subject_type === 'customer' ? binding : staff],
    total: 30,
    page: query?.page ?? 1,
    page_size: 25,
    role_counts: { staff: 30, customer: 12, admin: 3 },
  }));

  render(<LineIdentityWorkbench client={api} />);
  await screen.findByText(/同帳號月嫂/);

  // 翻至第 2 頁後，切換排序下拉 -> 重置為 page: 1 並同步表頭 aria-sort
  fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
  await screen.findByText('第 2／2 頁，共 30 筆');

  const sortSelect = screen.getByRole('combobox', { name: '排序方式' }) as HTMLSelectElement;
  expect(Array.from(sortSelect.options).map(option => option.value)).toEqual([
    'updated_desc', 'updated_asc', 'code_asc', 'code_desc',
  ]);
  fireEvent.change(sortSelect, { target: { value: 'code_asc' } });
  await waitFor(() => expect(api.listBindings).toHaveBeenLastCalledWith(
    expect.objectContaining({ subject_type: 'staff', sort: 'code_asc', page: 1 }),
    expect.any(Object),
  ));
  expect(screen.getByRole('columnheader', { name: /對象（編號）/ })).toHaveAttribute('aria-sort', 'ascending');

  // 再次翻至第 2 頁後，點擊表頭「對象（編號）」反轉為 code_desc，下拉同步且重置為 page: 1
  fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
  await screen.findByText('第 2／2 頁，共 30 筆');
  fireEvent.click(screen.getByRole('button', { name: /對象（編號）/ }));
  await waitFor(() => expect(api.listBindings).toHaveBeenLastCalledWith(
    expect.objectContaining({ subject_type: 'staff', sort: 'code_desc', page: 1 }),
    expect.any(Object),
  ));
  expect(sortSelect.value).toBe('code_desc');
  expect(screen.getByRole('columnheader', { name: /對象（編號）/ })).toHaveAttribute('aria-sort', 'descending');

  // 點擊另一表頭「更新時間」切換回 updated_desc，再次點擊反轉為 updated_asc
  fireEvent.click(screen.getByRole('button', { name: /更新時間/ }));
  await waitFor(() => expect(api.listBindings).toHaveBeenLastCalledWith(
    expect.objectContaining({ sort: 'updated_desc', page: 1 }),
    expect.any(Object),
  ));
  expect(sortSelect.value).toBe('updated_desc');

  fireEvent.click(screen.getByRole('button', { name: /更新時間/ }));
  await waitFor(() => expect(api.listBindings).toHaveBeenLastCalledWith(
    expect.objectContaining({ sort: 'updated_asc', page: 1 }),
    expect.any(Object),
  ));
  expect(sortSelect.value).toBe('updated_asc');

  // 翻至第 2 頁後，點擊「客戶」膠囊與輸入搜尋 -> 各別重置為 page: 1
  fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
  await screen.findByText('第 2／2 頁，共 30 筆');
  fireEvent.click(screen.getByRole('button', { name: /客戶/ }));
  await waitFor(() => expect(api.listBindings).toHaveBeenLastCalledWith(
    expect.objectContaining({ subject_type: 'customer', sort: 'updated_asc', page: 1 }),
    expect.any(Object),
  ));

  fireEvent.change(screen.getByRole('searchbox', { name: '搜尋姓名或案件編號' }), { target: { value: 'E033' } });
  await waitFor(() => expect(api.listBindings).toHaveBeenLastCalledWith(
    expect.objectContaining({ subject_type: 'customer', search: 'E033', page: 1 }),
    expect.any(Object),
  ));
});
