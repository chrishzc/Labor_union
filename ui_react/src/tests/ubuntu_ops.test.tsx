import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { UbuntuOpsPage, updateResult } from '../pages/UbuntuOpsPage';
import { ubuntuOpsClient as api, type Updater } from '../api/ubuntu_ops_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { sessionClient } from '../api/auth/session_client';
import { UnsavedChangesProvider } from '../components/UnsavedChanges';

vi.mock('../api/ubuntu_ops_client', () => ({
  ubuntuOpsClient: { backup: vi.fn(), drive: vi.fn(), updater: vi.fn(), apply: vi.fn(), checkUpdate: vi.fn(), run: vi.fn(), saveDrive: vi.fn() },
}));
vi.mock('../api/auth/session_client', () => ({
  getAdminSessionScopeRevision: () => 0,
  subscribeAdminSessionScope: () => () => {},
  sessionClient: { getUser: vi.fn() },
}));

const updater: Updater = {
  enabled: true, time: '02:00', version: 1, current: '1.0.0', previous: null, configured: true,
  base_url: 'https://example.test', channel: 'stable', mode: 'manual', public_key_ready: true,
  download_key_ready: false, hooks_ready: true, check_fresh: true, missing_hooks: [],
  last_check: { status: 'available', target_version: '1.1.0', checked_at: '2026-01-01T00:00:00Z' }, operation: null,
};

describe('Ubuntu 維運', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(api.backup).mockResolvedValue({ enabled: true, time: '03:00', version: 1, retention: 5, last_run: null, recent_backups: [] });
    vi.mocked(api.drive).mockResolvedValue({ configured: false, drive_id: null, folder_id: null, version: 1, credential_configured: false, client_email: null, last_upload: null, last_test: null });
    vi.mocked(api.updater).mockResolvedValue(updater);
  });
  afterEach(() => vi.useRealTimers());
  async function open() {
    await act(async () => { render(<UnsavedChangesProvider><UbuntuOpsPage /></UnsavedChangesProvider>); });
  }

  it('一般管理員可操作備份和雲端硬碟', async () => {
    vi.mocked(sessionClient.getUser).mockReturnValue({ is_root: false } as NonNullable<ReturnType<typeof sessionClient.getUser>>);
    vi.mocked(api.run).mockResolvedValue({ accepted: true });
    vi.mocked(api.saveDrive).mockResolvedValue({ version: 2 });
    await open();
    expect(screen.getAllByRole('heading', { level: 2 })).toHaveLength(3);
    fireEvent.click(screen.getByRole('button', { name: '立即執行備份' }));
    fireEvent.click(screen.getByRole('button', { name: '確認開始備份' }));
    await waitFor(() => expect(api.run).toHaveBeenCalledTimes(1));
    fireEvent.change(screen.getByLabelText('共用雲端硬碟 ID'), { target: { value: 'test-drive-id' } });
    fireEvent.change(screen.getByLabelText('資料夾 ID'), { target: { value: 'test-folder-id' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存雲端設定' }));
    await waitFor(() => expect(api.saveDrive).toHaveBeenCalledExactlyOnceWith({ drive_id: 'test-drive-id', folder_id: 'test-folder-id', expected_version: 1 }));
    expect(screen.getByLabelText('上傳 Service Account JSON')).toBeEnabled();
  });

  it('一般管理員在原區塊展開內嵌確認並可直接更新，遇到 502 和其他操作不誤判，僅同一操作且實際版本相符才成功', async () => {
    vi.useFakeTimers();
    vi.mocked(sessionClient.getUser).mockReturnValue({ is_root: false } as NonNullable<ReturnType<typeof sessionClient.getUser>>);
    const finished = { ...updater, current: '1.1.0', operation: { operation_id: 'op', status: 'succeeded' as const, target_version: '1.1.0' } };
    vi.mocked(api.updater).mockResolvedValueOnce(updater)
      .mockRejectedValueOnce(new ApiHttpError(502, 'bad_gateway', 'synthetic'))
      .mockResolvedValueOnce({ ...finished, operation: { ...finished.operation, operation_id: 'other' } })
      .mockResolvedValueOnce(finished);
    vi.mocked(api.apply).mockResolvedValue({ operation_id: 'op', target_version: '1.1.0' });
    await open();
    fireEvent.click(screen.getByRole('button', { name: '手動更新至 1.1.0' }));
    expect(document.querySelector('dialog')).toBeNull();
    expect(screen.queryByLabelText('輸入目標版本號')).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/TOTP/)).not.toBeInTheDocument();
    expect(screen.getByText('目前 1.0.0 → 目標 1.1.0。系統可能中斷約 1 分鐘；若更新失敗，系統會嘗試回滾。')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '確認更新' })).toBeEnabled();
    expect(screen.getByRole('button', { name: '取消' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(screen.queryByText('目前 1.0.0 → 目標 1.1.0。系統可能中斷約 1 分鐘；若更新失敗，系統會嘗試回滾。')).not.toBeInTheDocument();
    expect(api.apply).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '手動更新至 1.1.0' }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '確認更新' })); });
    expect(api.apply).toHaveBeenCalledExactlyOnceWith({ target_version: '1.1.0', expected_current_version: '1.0.0' });
    await act(async () => { await vi.advanceTimersByTimeAsync(8000); });
    expect(screen.getByText(/正在更新與重啟/)).toBeInTheDocument();
    expect(screen.queryByText('已更新至 1.1.0')).not.toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(screen.getByText('已更新至 1.1.0')).toBeInTheDocument();
  });

  it('更新回應遺失時只能查結果，不會重送更新', async () => {
    vi.mocked(api.apply).mockRejectedValue(new ApiHttpError(503, 'service_unavailable', 'synthetic'));
    await open();
    fireEvent.click(screen.getByRole('button', { name: '手動更新至 1.1.0' }));
    expect(document.querySelector('dialog')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '確認更新' }));
    const check = await screen.findByRole('button', { name: '查詢更新結果' });
    fireEvent.click(check);
    await waitFor(() => expect(api.updater).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('button', { name: '手動更新至 1.1.0' })).toBeDisabled();
    expect(api.apply).toHaveBeenCalledTimes(1);
  });

  it('缺安全步驟時不能提交更新', async () => {
    vi.mocked(sessionClient.getUser).mockReturnValue({ is_root: false } as NonNullable<ReturnType<typeof sessionClient.getUser>>);
    vi.mocked(api.updater).mockResolvedValue({ ...updater, hooks_ready: false, missing_hooks: ['snapshot'] });
    await open();
    expect(screen.getByRole('button', { name: '手動更新至 1.1.0' })).toBeDisabled();
    expect(screen.getByText(/缺少安全步驟：snapshot/)).toBeInTheDocument();
    expect(api.apply).not.toHaveBeenCalled();
  });

  it('後端成功回執與運作版本不一致時保持未知', () => {
    expect(updateResult({ ...updater, operation: { operation_id: 'op', status: 'succeeded', target_version: '1.1.0' } },
      { id: 'op', target: '1.1.0', until: 0 })).toBe('unknown');
  });

  it('schema_gate_failed 於最近更新摘要與即時失敗提示皆顯示資料庫 migration 說明', async () => {
    vi.useFakeTimers();
    vi.mocked(sessionClient.getUser).mockReturnValue({ is_root: false } as NonNullable<ReturnType<typeof sessionClient.getUser>>);
    const failed = {
      ...updater,
      current: '1.0.0',
      operation: { operation_id: 'op-gate', status: 'failed' as const, target_version: '1.1.0', error: 'schema_gate_failed' },
    };
    vi.mocked(api.updater).mockResolvedValueOnce(updater).mockResolvedValueOnce(failed);
    vi.mocked(api.apply).mockResolvedValue({ operation_id: 'op-gate', target_version: '1.1.0' });
    await open();

    fireEvent.click(screen.getByRole('button', { name: '手動更新至 1.1.0' }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '確認更新' })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });

    const expectedHint = '資料庫結構檢查未通過（此版本包含資料庫變更，請先於主機執行資料庫 migration 後再更新）';
    expect(screen.getByText(`最近更新：1.1.0，失敗（${expectedHint}）。`)).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(`更新失敗。目前運作版本：1.0.0。${expectedHint}`);
  });

  it('rolled_back 狀態於最近更新摘要顯示「已回滾」', async () => {
    vi.mocked(api.updater).mockResolvedValue({
      ...updater,
      operation: { operation_id: 'op-rb', status: 'rolled_back', target_version: '1.1.0', error: 'candidate_health_failed' },
    });
    await open();
    expect(screen.getByText('最近更新：1.1.0，已回滾（新版本啟動健康檢查未通過，已自動回滾）。')).toBeInTheDocument();
  });
});
