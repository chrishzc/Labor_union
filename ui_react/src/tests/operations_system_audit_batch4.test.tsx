import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PaymentReminderSchedulePanel } from '../components/PaymentReminderSchedulePanel';
import { UnsavedChangesProvider, useUnsavedChanges } from '../components/UnsavedChanges';
import { ContractTemplatesPage } from '../pages/ContractTemplatesPage';
import { DatabaseBackupPage } from '../pages/DatabaseBackupPage';
import { ApiHttpError } from '../api/shared/typed_errors';
import type { PaymentReminderSettings } from '../api/line_order_groups/payment_reminder_schedule_client';

const { backupRead, backupSave, templateQuery, templateInspect } = vi.hoisted(() => ({
  backupRead: vi.fn(), backupSave: vi.fn(), templateQuery: vi.fn(), templateInspect: vi.fn(),
}));
vi.mock('../api/database_backup_client', () => ({ databaseBackupClient: { read: backupRead, save: backupSave } }));
vi.mock('../api/contract_templates/contract_templates_client', () => ({
  contractTemplatesClient: { query: templateQuery, inspect: templateInspect },
}));

beforeEach(() => { vi.resetAllMocks(); });
afterEach(cleanup);

const savedSchedule: PaymentReminderSettings = {
  revision: 4, timezone: 'Asia/Taipei', followup_after_hours: 24, followup_limit: 1,
  schedule: { deposit_mode: 'daily', deposit_time: '14:00', first_time: '09:00', second_time: '10:00', overdue_time: '11:00' },
};
const backupStatus = {
  configured: true, storage_ready: true, enabled: true, time: '18:00', version: 3,
  storage_message: '備份作業可用', disaster_recovery_ready: true, last_backup: null, last_result: null,
};

function UnrelatedDirtyDraft() {
  useUnsavedChanges('測試草稿', [{ label: '欄位映射', before: '原始', after: '尚未儲存' }]);
  return null;
}

function pickFile(input: HTMLInputElement, file: File) {
  Object.defineProperty(input, 'value', { configurable: true, writable: true, value: file.name });
  fireEvent.change(input, { target: { files: [file] } });
}

describe('第四批營運系統回歸', () => {
  it('B4-01: 定時欄位清空時仍禁止儲存，切換立即後可試算及儲存原有效時刻', async () => {
    const save = vi.fn().mockResolvedValue({ ...savedSchedule, revision: 5, schedule: { ...savedSchedule.schedule, deposit_mode: 'immediate' } });
    render(<PaymentReminderSchedulePanel client={{ get: vi.fn().mockResolvedValue(savedSchedule), save }} />);
    const time = await screen.findByLabelText('訂金寄送時間');
    const mode = screen.getByRole('combobox', { name: '訂金提醒時機' });
    const submit = screen.getByRole('button', { name: '儲存提醒排程' });
    fireEvent.change(screen.getByRole('combobox', { name: '試算款項期別' }), { target: { value: 'deposit' } });
    fireEvent.change(time, { target: { value: '' } });
    expect(submit).toBeDisabled();
    expect(save).not.toHaveBeenCalled();
    fireEvent.change(mode, { target: { value: 'immediate' } });
    expect(time).toBeDisabled();
    expect(screen.getByText('原繳費提醒')).toBeVisible();
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    await waitFor(() => expect(save).toHaveBeenCalledWith(expect.objectContaining({
      expected_revision: 4,
      schedule: { ...savedSchedule.schedule, deposit_mode: 'immediate' },
    })));
  });

  it('B4-D02: 已載入清單的重讀失敗會指向實際按鈕', async () => {
    const get = vi.fn().mockResolvedValueOnce(savedSchedule).mockRejectedValueOnce(new Error('synthetic offline'));
    render(<PaymentReminderSchedulePanel client={{ get, save: vi.fn() }} />);
    fireEvent.click(await screen.findByRole('button', { name: '重新讀取' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('請按「重新讀取」');
    expect(screen.getByRole('button', { name: '重新讀取' })).toBeEnabled();
  });

  it('B4-05: 拒絕非 Excel 檔後重置原生欄位且不送讀取要求', async () => {
    templateQuery.mockReturnValue(new Promise(() => {}));
    render(<ContractTemplatesPage />);
    const input = screen.getByLabelText('上傳 Excel 模板') as HTMLInputElement;
    pickFile(input, new File(['sample'], 'sample.txt'));
    expect(await screen.findByText('請選擇 .xlsx 格式的 Excel 模板。')).toBeVisible();
    expect(input.value).toBe('');
    expect(templateInspect).not.toHaveBeenCalled();
  });

  it('B4-05: 取消捨棄同一檔仍可重選，沒有開始上傳', async () => {
    templateQuery.mockReturnValue(new Promise(() => {}));
    render(<UnsavedChangesProvider><UnrelatedDirtyDraft /><ContractTemplatesPage /></UnsavedChangesProvider>);
    const input = screen.getByLabelText('上傳 Excel 模板') as HTMLInputElement;
    const file = new File(['sample'], 'sample.xlsx');
    pickFile(input, file);
    fireEvent.click(await screen.findByRole('button', { name: '繼續編輯' }));
    expect(input.value).toBe('');
    expect(templateInspect).not.toHaveBeenCalled();
    pickFile(input, file);
    expect(await screen.findByRole('button', { name: '繼續編輯' })).toBeVisible();
  });

  it.each([
    [409, 'backup_schedule_stale', '備份排程已更新。'],
    [422, 'invalid_backup_time', '請確認每天執行時間'],
    [500, 'internal_error', '無法確認備份時間是否已儲存'],
  ])('B4-06: 隔離後端 %i 錯誤保留原輸入且不顯示原始訊息', async (status, code, safeCopy) => {
    backupRead.mockResolvedValue(backupStatus);
    backupSave.mockRejectedValue(new ApiHttpError(status, code, 'SYNTHETIC-INTERNAL-MARKER'));
    render(<DatabaseBackupPage />);
    const input = await screen.findByLabelText('每天執行時間');
    fireEvent.change(input, { target: { value: '19:30' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存時間' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(safeCopy);
    expect(screen.queryByText('SYNTHETIC-INTERNAL-MARKER')).not.toBeInTheDocument();
    expect(input).toHaveValue('19:30');
    expect(backupSave).toHaveBeenCalledTimes(1);
    if (status === 409) {
      fireEvent.click(screen.getByRole('button', { name: '重新載入備份排程' }));
      await waitFor(() => expect(backupRead).toHaveBeenCalledTimes(2));
      expect(input).toHaveValue('19:30');
      expect(backupSave).toHaveBeenCalledTimes(1);
    }
  });
});

vi.mock("../api/ubuntu_ops_client", () => ({ ubuntuOpsClient: { availability: () => Promise.resolve({ available: false }) } }));
