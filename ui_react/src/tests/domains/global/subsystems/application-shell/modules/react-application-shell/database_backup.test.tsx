import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { DatabaseBackupPage } from '../../../../../../../pages/DatabaseBackupPage';
import { UnsavedChangesProvider } from '../../../../../../../components/UnsavedChanges';
import { databaseBackupClient as client } from '../../../../../../../api/database_backup_client';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { ubuntuOpsClient as ops } from '../../../../../../../api/ubuntu_ops_client';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { NAV_ITEMS, PAGE_SECTION_MAP } from '../../../../../../../components/MasterLayout';

vi.mock('../../../../../../../api/database_backup_client', () => ({ databaseBackupClient: { read: vi.fn(), save: vi.fn() } }));
const initial = { configured: true, enabled: true, time: '18:00', version: 3,
  storage_ready: true, storage_message: 'NAS 備份區目前可讀取；備份時會再驗證寫入。', disaster_recovery_ready: false,
  last_backup: '2026-10-30T10:00:00Z', last_result: { status: 'passed' as const, time: '2026-10-30T10:00:00Z' } };
const show = () => render(<UnsavedChangesProvider><DatabaseBackupPage /></UnsavedChangesProvider>);

describe('資料庫備份時間', () => {
  beforeEach(() => { vi.resetAllMocks(); vi.mocked(client.read).mockResolvedValue(initial); vi.mocked(ops.availability).mockResolvedValue({ available: false }); });
  it('一般管理員從 Ubuntu 入口可操作維運卡片，不沿用 Windows 排程 API', async () => {
    const user = vi.spyOn(sessionClient, 'getUser').mockReturnValue({ is_root: false } as NonNullable<ReturnType<typeof sessionClient.getUser>>);
    vi.mocked(ops.availability).mockResolvedValue({ available: true });
    vi.mocked(ops.backup).mockResolvedValue({ enabled: true, time: '03:00', version: 1, retention: 5, last_run: null, recent_backups: [] });
    vi.mocked(ops.drive).mockResolvedValue({ configured: false, drive_id: null, folder_id: null, version: 1, credential_configured: false, client_email: null, last_upload: null, last_test: null });
    vi.mocked(ops.updater).mockResolvedValue({
      enabled: false, time: '02:00', version: 1, current: '1.0.0', previous: null,
      configured: true, base_url: null, channel: null, mode: null,
      public_key_ready: true, download_key_ready: false, hooks_ready: true, check_fresh: false,
      missing_hooks: [], last_check: null, operation: null,
    });
    show();
    expect(await screen.findByRole('button', { name: '立即執行備份' })).toBeEnabled();
    expect(await screen.findByLabelText('上傳 Service Account JSON')).toBeEnabled();
    fireEvent.click(await screen.findByRole('button', { name: '立即檢查更新' }));
    await waitFor(() => expect(ops.checkUpdate).toHaveBeenCalledTimes(1));
    expect(client.read).not.toHaveBeenCalled();
    user.mockRestore();
  });
  it('位於稽核與系統，顯示每天18:00及最近備份，修改時帶入版本', async () => {
    expect(PAGE_SECTION_MAP['database-backup']).toBe('audit');
    expect(NAV_ITEMS.find(item => item.id === 'database-backup')?.label).toBe('資料庫備份');
    vi.mocked(client.save).mockResolvedValue({ ...initial, time: '17:30', version: 4 });
    show();
    const input = await screen.findByLabelText('每天執行時間');
    expect(input).toHaveValue('18:00');
    expect(screen.getByText(/最近 14 天全部保留，最近 8 週每週保留最新一份，最近 12 個月每月保留最新一份/)).toBeInTheDocument();
    expect(screen.getByText(/既有備份、手動及升級前備份不自動刪除/)).toBeInTheDocument();
    fireEvent.change(input, { target: { value: '17:30' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存時間' }));
    await screen.findByText('已設定每天 17:30 自動備份。');
    expect(client.save).toHaveBeenCalledWith('17:30', 3);
  });
  it('開發機未設定時不能啟用排程，也不會呼叫儲存', async () => {
    vi.mocked(client.read).mockResolvedValue({ ...initial, configured: false, enabled: false, last_backup: null });
    show();
    expect(await screen.findByRole('button', { name: '啟用每日備份' })).toBeDisabled();
    expect(screen.getByText(/尚未完成正式電腦/)).toBeInTheDocument();
    expect(client.save).not.toHaveBeenCalled();
  });
  it('顯示備份失敗；儲存衝突不會冒充成功或重試', async () => {
    vi.mocked(client.read).mockResolvedValue({ ...initial, last_result: { status: 'failed', time: '2026-10-30T10:00:00Z' } });
    vi.mocked(client.save).mockRejectedValue(new ApiHttpError(409, 'backup_schedule_stale', 'SYNTHETIC-INTERNAL-MARKER'));
    show();
    await screen.findByText(/最近一次備份失敗/);
    fireEvent.click(screen.getByRole('button', { name: '儲存時間' }));
    await waitFor(() => expect(screen.getByText(/備份排程已更新/)).toBeInTheDocument());
    expect(client.save).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/已設定每天/)).not.toBeInTheDocument();
  });
  it('reads the new backup schedule after a typed stale conflict without retrying the write', async () => {
    vi.mocked(client.save)
      .mockRejectedValueOnce(new ApiHttpError(409, 'backup_schedule_stale', '備份時間已由其他人修改，請重新載入後再儲存。'))
      .mockResolvedValueOnce({ ...initial, time: '17:30', version: 5 });
    vi.mocked(client.read).mockResolvedValueOnce(initial)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ ...initial, time: '20:00', version: 4 });
    show();
    const input = await screen.findByLabelText('每天執行時間');
    fireEvent.change(input, { target: { value: '17:30' } });
    const save = screen.getByRole('button', { name: '儲存時間' });
    fireEvent.click(save);
    const reload = await screen.findByRole('button', { name: '重新載入備份排程' });
    expect(save).toBeDisabled();
    fireEvent.click(reload);
    expect(await screen.findByRole('alert')).toHaveTextContent('無法讀取最新備份排程');
    expect(input).toHaveValue('17:30');
    expect(save).toBeDisabled();
    fireEvent.click(reload);
    expect(await screen.findByText('每天 20:00')).toBeInTheDocument();
    expect(input).toHaveValue('17:30');
    expect(client.save).toHaveBeenCalledTimes(1);
    fireEvent.click(save);
    await screen.findByText('已設定每天 17:30 自動備份。');
    expect(client.save).toHaveBeenLastCalledWith('17:30', 4);
  });
  it('NAS離線時停止啟用，顯示不回存本機與待復原演練狀態', async () => {
    vi.mocked(client.read).mockResolvedValue({ ...initial, enabled: false, storage_ready: false,
      storage_message: 'NAS 備份區目前無法使用，備份不會改存本機。' });
    show();
    expect(await screen.findByRole('button', { name: '啟用每日備份' })).toBeDisabled();
    expect(screen.getByText('NAS 備份區目前無法使用，備份不會改存本機。')).toBeInTheDocument();
    expect(screen.getByText('正式復原演練與備份隔離性仍待維護人員驗收。')).toBeInTheDocument();
    expect(client.save).not.toHaveBeenCalled();
  });
  it('備份成功但清理未完成時保留成功時間並顯示警告', async () => {
    vi.mocked(client.read).mockResolvedValue({ ...initial, last_result: { status: 'passed', time: initial.last_backup,
      message: '備份已完成，過期備份清理未完成；請通知維護人員。' } });
    show();
    expect(await screen.findByText('備份已完成，過期備份清理未完成；請通知維護人員。')).toBeInTheDocument();
    expect(screen.queryByText(/最近一次備份失敗/)).not.toBeInTheDocument();
  });
});

vi.mock('../../../../../../../api/ubuntu_ops_client', () => ({
  ubuntuOpsClient: { availability: vi.fn(), backup: vi.fn(), drive: vi.fn(), updater: vi.fn(), run: vi.fn(), checkUpdate: vi.fn() },
}));
