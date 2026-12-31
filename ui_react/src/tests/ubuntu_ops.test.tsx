import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { UbuntuOpsPage, backupPollResult, updateResult } from '../pages/UbuntuOpsPage';
import { ubuntuOpsClient as api, type Backup, type Updater } from '../api/ubuntu_ops_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { sessionClient } from '../api/auth/session_client';
import { UnsavedChangesProvider } from '../components/UnsavedChanges';

vi.mock('../api/ubuntu_ops_client', () => ({
  ubuntuOpsClient: { backup: vi.fn(), drive: vi.fn(), updater: vi.fn(), apply: vi.fn(), checkUpdate: vi.fn(), run: vi.fn(), saveDrive: vi.fn(), schedule: vi.fn() },
}));
vi.mock('../api/auth/session_client', () => ({
  getAdminSessionScopeRevision: () => 0,
  subscribeAdminSessionScope: () => () => {},
  sessionClient: { getUser: vi.fn() },
}));

const updater: Updater = {
  enabled: true, time: '02:00', version: 1, current: '1.0.0', previous: null, configured: true,
  base_url: 'https://example.test', channel: 'stable', mode: 'notify', public_key_ready: true,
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

  it('維運頁以專用卡片、主次按鈕與表單樣式呈現原有操作', async () => {
    await open();
    expect(document.querySelectorAll('.ubuntu-ops-page .ubuntu-ops-card')).toHaveLength(3);
    expect(screen.getByRole('button', { name: '立即執行備份' })).toHaveClass('ubuntu-ops-primary');
    expect(screen.getByRole('button', { name: '重新整理備份狀態' })).toHaveClass('ubuntu-ops-secondary');
    expect(screen.getByRole('button', { name: '儲存雲端設定' })).toHaveClass('ubuntu-ops-primary');
    expect(screen.getByRole('button', { name: '測試連線' })).toHaveClass('ubuntu-ops-secondary');
    expect(screen.getByRole('button', { name: '手動更新至 1.1.0' })).toHaveClass('ubuntu-ops-primary');
    expect(screen.getByLabelText('共用雲端硬碟 ID')).toHaveClass('ubuntu-ops-input');
    expect(screen.getByLabelText('上傳 Service Account JSON')).toHaveClass('ubuntu-ops-file');
    fireEvent.click(screen.getByRole('button', { name: '立即執行備份' }));
    expect(screen.getByRole('button', { name: '確認開始備份' })).toHaveClass('ubuntu-ops-primary');
    expect(screen.getByRole('button', { name: '取消' })).toHaveClass('ubuntu-ops-secondary');
    expect(api.run).not.toHaveBeenCalled();
  });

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

  it('已設定 notify 的每日排程可明確切為 auto 並讀回，不會觸發手動更新', async () => {
    const updated = { ...updater, mode: 'auto', version: 2 };
    vi.mocked(api.updater).mockResolvedValueOnce(updater).mockResolvedValueOnce(updated);
    vi.mocked(api.schedule).mockResolvedValue(updated);
    await open();
    expect(screen.getByLabelText('更新模式')).toHaveValue('notify');
    expect(screen.getByText(/排程只檢查，不安裝/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('更新模式'), { target: { value: 'auto' } });
    expect(screen.getByText(/更新期間可能短暫中斷服務/)).toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '儲存每日檢查更新排程' })); });
    expect(api.schedule).toHaveBeenCalledExactlyOnceWith('updater', {
      enabled: true, time: '02:00', expected_version: 1, mode: 'auto',
    });
    await waitFor(() => expect(screen.getByText(/排程發現新版時自動安裝/)).toBeInTheDocument());
    expect(screen.getByRole('button', { name: '手動更新至 1.1.0' })).toBeEnabled();
    expect(api.apply).not.toHaveBeenCalled();
    expect(api.checkUpdate).not.toHaveBeenCalled();
  });

  it('自動模式的排程可切回只通知，備份排程不帶更新模式', async () => {
    vi.mocked(api.updater).mockResolvedValueOnce({ ...updater, mode: 'auto' }).mockResolvedValueOnce(updater);
    vi.mocked(api.schedule).mockResolvedValue({});
    await open();
    expect(screen.getByLabelText('更新模式')).toHaveValue('auto');
    fireEvent.change(screen.getByLabelText('更新模式'), { target: { value: 'notify' } });
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '儲存每日檢查更新排程' })); });
    expect(api.schedule).toHaveBeenCalledWith('updater', {
      enabled: true, time: '02:00', expected_version: 1, mode: 'notify',
    });
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '儲存每日自動備份排程' })); });
    expect(api.schedule).toHaveBeenCalledWith('backup', { enabled: true, time: '03:00', expected_version: 1 });
  });

  it('缺安全步驟時禁止啟用 auto，仍可只檢查', async () => {
    vi.mocked(api.updater).mockResolvedValue({ ...updater, hooks_ready: false, missing_hooks: ['snapshot'] });
    await open();
    fireEvent.change(screen.getByLabelText('更新模式'), { target: { value: 'auto' } });
    expect(screen.getByRole('button', { name: '儲存每日檢查更新排程' })).toBeDisabled();
    expect(screen.getByText(/無法啟用自動安裝/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('更新模式'), { target: { value: 'notify' } });
    expect(screen.getByRole('button', { name: '儲存每日檢查更新排程' })).toBeEnabled();
    expect(api.apply).not.toHaveBeenCalled();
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

  it.each([
    ['schema_gate_failed', '資料庫結構檢查未通過（此版本包含資料庫變更，請先於主機執行資料庫 migration 後再更新）'],
    ['schema_migrate_failed', '受控資料庫遷移未通過（本次更新已停止，請核對快照與資料庫狀態，必要時交由主機管理者人工維護）'],
  ])('%s 於最近更新摘要與即時失敗提示皆顯示資料庫維護說明', async (error, expectedHint) => {
    vi.useFakeTimers();
    vi.mocked(sessionClient.getUser).mockReturnValue({ is_root: false } as NonNullable<ReturnType<typeof sessionClient.getUser>>);
    const failed = {
      ...updater,
      current: '1.0.0',
      operation: { operation_id: 'op-gate', status: 'failed' as const, target_version: '1.1.0', error },
    };
    vi.mocked(api.updater).mockResolvedValueOnce(updater).mockResolvedValueOnce(failed);
    vi.mocked(api.apply).mockResolvedValue({ operation_id: 'op-gate', target_version: '1.1.0' });
    await open();

    fireEvent.click(screen.getByRole('button', { name: '手動更新至 1.1.0' }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '確認更新' })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });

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

  it('backupPollResult 依 last_run.finished_at 與狀態判斷等待、成功與失敗', () => {
    const base: Backup = { enabled: true, time: '03:00', version: 1, retention: 5, last_run: null, recent_backups: [] };
    expect(backupPollResult(base, null)).toBe('waiting');
    expect(backupPollResult({ ...base, last_run: { status: 'passed', finished_at: '2026-12-17T01:00:00Z' } }, '2026-12-17T01:00:00Z')).toBe('waiting');
    expect(backupPollResult({ ...base, last_run: { status: 'passed', finished_at: '2026-12-17T02:00:00Z' } }, '2026-12-17T01:00:00Z')).toBe('succeeded');
    expect(backupPollResult({ ...base, last_run: { status: 'failed', finished_at: '2026-12-17T02:00:00Z' } }, '2026-12-17T01:00:00Z')).toBe('failed');
  });

  it('備份進行中顯示提示、停用觸發按鈕並耐受 502 與舊時間戳，新完成結果回來後自動結束輪詢', async () => {
    vi.useFakeTimers();
    const initial: Backup = {
      enabled: true,
      time: '03:00',
      version: 1,
      retention: 5,
      last_run: { status: 'passed', finished_at: '2026-12-16T03:00:00Z' },
      recent_backups: [],
    };
    const finished: Backup = {
      ...initial,
      last_run: { status: 'passed', finished_at: '2026-12-17T03:00:00Z' },
      recent_backups: [{ archive: 'union-20261217T030000Z.backup', bytes: 1024, created_at: '2026-12-17T03:00:00Z', uploaded: true }],
    };
    vi.mocked(api.backup)
      .mockResolvedValueOnce(initial)
      .mockRejectedValueOnce(new ApiHttpError(502, 'bad_gateway', 'synthetic'))
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(finished);
    vi.mocked(api.run).mockResolvedValue({ accepted: true });
    await open();

    fireEvent.click(screen.getByRole('button', { name: '立即執行備份' }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '確認開始備份' })); });

    expect(screen.getByRole('status')).toHaveTextContent('正在執行備份並短暫暫停服務（約 1～2 分鐘），完成後將自動更新狀態，請勿關閉分頁。');
    expect(screen.getByRole('button', { name: '立即執行備份' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '儲存每日自動備份排程' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '重新整理備份狀態' })).toBeEnabled();

    await act(async () => { await vi.advanceTimersByTimeAsync(8000); });
    expect(screen.getByRole('status')).toHaveTextContent('正在執行備份');
    expect(screen.queryByText(/備份完成/)).not.toBeInTheDocument();

    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(screen.getByRole('status')).toHaveTextContent('備份完成（已上傳雲端硬碟）。');
    expect(screen.getByRole('button', { name: '立即執行備份' })).toBeEnabled();
  });

  it('api.run 遇到 502 時不顯示錯誤而自動進入輪詢，並在失敗結果回來後顯示失敗警示', async () => {
    vi.useFakeTimers();
    const initial: Backup = {
      enabled: true,
      time: '03:00',
      version: 1,
      retention: 5,
      last_run: { status: 'passed', finished_at: '2026-12-16T03:00:00Z' },
      recent_backups: [],
    };
    const failed: Backup = {
      ...initial,
      last_run: { status: 'failed', finished_at: '2026-12-17T03:05:00Z' },
    };
    vi.mocked(api.backup).mockResolvedValueOnce(initial).mockResolvedValueOnce(failed);
    vi.mocked(api.run).mockRejectedValue(new ApiHttpError(502, 'bad_gateway', 'synthetic'));
    await open();

    fireEvent.click(screen.getByRole('button', { name: '立即執行備份' }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '確認開始備份' })); });

    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('已送出備份要求；服務可能已短暫暫停進行備份，系統將自動輪詢結果。');

    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(screen.getByRole('alert')).toHaveTextContent('備份失敗，請檢查主機備份日誌。');
  });

  it('api.run 遇到 409 時顯示衝突錯誤且不進入輪詢', async () => {
    vi.useFakeTimers();
    vi.mocked(api.run).mockRejectedValue(new ApiHttpError(409, 'conflict', 'synthetic'));
    await open();

    fireEvent.click(screen.getByRole('button', { name: '立即執行備份' }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '確認開始備份' })); });

    expect(screen.getByRole('alert')).toHaveTextContent('狀態已變更，或另一項維運工作正在執行。請重新載入狀態。');
    expect(screen.queryByText(/正在執行備份|系統將自動輪詢結果/)).not.toBeInTheDocument();

    await act(async () => { await vi.advanceTimersByTimeAsync(8000); });
    expect(api.backup).toHaveBeenCalledTimes(1);
  });
});
