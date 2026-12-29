import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AccountManagementPage } from '../pages/AccountManagementPage';
import { UnsavedChangesProvider } from '../components/UnsavedChanges';
import { accountDirectoryClient } from '../api/access/account_directory_client';
import { accountCenterClient } from '../api/access/account_center_client';
import { ApiHttpError } from '../api/shared/typed_errors';

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const username = 'batch4-synthetic';
const password = 'synthetic-password-one';
const receipt = {
  operation: 'account-create' as const, target_account_id: 34, resulting_access_control_version: 1,
  receipt_identity: 'a'.repeat(64), replayed: false,
};

async function openCreate() {
  const open = await screen.findByRole('button', { name: /建立工作人員帳號/ });
  await waitFor(() => expect(open).toBeEnabled());
  fireEvent.click(open);
}

function fillDraft() {
  fireEvent.change(screen.getByLabelText('新帳號'), { target: { value: username } });
  fireEvent.change(screen.getByLabelText('顯示名稱'), { target: { value: '隔離帳號' } });
  fireEvent.change(screen.getByLabelText('新密碼'), { target: { value: password } });
}

function submit() { fireEvent.click(screen.getByRole('button', { name: '確認執行' })); }

describe('第四批帳號命令回歸', () => {
  it('B4-02: 繼續編輯保留草稿，捨棄或成功建立後重開草稿為空', async () => {
    vi.spyOn(accountDirectoryClient, 'query').mockResolvedValue([]);
    const create = vi.spyOn(accountCenterClient, 'create').mockResolvedValue(receipt);
    render(<UnsavedChangesProvider><AccountManagementPage /></UnsavedChangesProvider>);
    await openCreate();
    fillDraft();
    fireEvent.click(screen.getByRole('button', { name: '關閉帳號操作' }));
    fireEvent.click(await screen.findByRole('button', { name: '繼續編輯' }));
    expect(screen.getByLabelText('新帳號')).toHaveValue(username);
    expect(screen.getByLabelText('新密碼')).toHaveValue(password);
    fireEvent.click(screen.getByRole('button', { name: '關閉帳號操作' }));
    fireEvent.click(await screen.findByRole('button', { name: '捨棄變更並離開' }));
    await openCreate();
    expect(screen.getByLabelText('新帳號')).toHaveValue('');
    expect(screen.getByLabelText('顯示名稱')).toHaveValue('');
    expect(screen.getByLabelText('新密碼')).toHaveValue('');
    fillDraft();
    submit();
    await screen.findByText('工作人員帳號已建立。');
    expect(create).toHaveBeenCalledOnce();
    await openCreate();
    expect(screen.getByLabelText('新帳號')).toHaveValue('');
    expect(screen.getByLabelText('顯示名稱')).toHaveValue('');
    expect(screen.getByLabelText('新密碼')).toHaveValue('');
  });

  it('B4-03/04: 欄位拒絕保留資料，原意保留鍵，修改密碼才用新鍵', async () => {
    vi.spyOn(accountDirectoryClient, 'query').mockResolvedValue([]);
    const create = vi.spyOn(accountCenterClient, 'create').mockRejectedValue(new ApiHttpError(422, 'validation_error', 'synthetic details'));
    render(<AccountManagementPage />);
    await openCreate();
    fillDraft();
    submit();
    expect(await screen.findByRole('alert')).toHaveTextContent('請確認帳號操作的必填欄位與格式。');
    expect(screen.getByLabelText('新帳號')).toHaveValue(username);
    expect(screen.getByLabelText('新密碼')).toHaveValue(password);
    submit();
    await waitFor(() => expect(create).toHaveBeenCalledTimes(2));
    await screen.findByRole('alert');
    fireEvent.change(screen.getByLabelText('新密碼'), { target: { value: 'synthetic-password-two' } });
    submit();
    await waitFor(() => expect(create).toHaveBeenCalledTimes(3));
    const keys = create.mock.calls.map(([command]) => command.idempotency_key);
    expect(keys[0]).toBe(keys[1]);
    expect(keys[2]).not.toBe(keys[1]);
    expect(keys.every(key => !key.includes('synthetic-password'))).toBe(true);
  });

  it('B4-03: 建立結果未定時須先讀取清冊，原樣重送保留鍵', async () => {
    const query = vi.spyOn(accountDirectoryClient, 'query').mockResolvedValue([]);
    const create = vi.spyOn(accountCenterClient, 'create')
      .mockRejectedValueOnce(new ApiHttpError(503, 'unavailable', 'SYNTHETIC-INTERNAL-MARKER'))
      .mockResolvedValueOnce({ ...receipt, replayed: true });
    render(<AccountManagementPage />);
    await openCreate();
    fillDraft();
    submit();
    expect(await screen.findByRole('alert')).toHaveTextContent('請先重新查詢帳號清冊');
    expect(screen.queryByText('SYNTHETIC-INTERNAL-MARKER')).not.toBeInTheDocument();
    submit();
    expect(create).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('button', { name: '核對帳號清冊' }));
    await waitFor(() => expect(query).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(/原操作尚未確認/)).toBeVisible();
    submit();
    await screen.findByText('工作人員帳號已建立。');
    expect(create.mock.calls[1]?.[0].idempotency_key).toBe(create.mock.calls[0]?.[0].idempotency_key);
  });

  it('refreshes the actual account version and preserves the password before explicit retry', async () => {
    const user = { id: 2, username: 'operator-user', display_name: '操作員', enabled: true, is_root: false, access_control_version: 2 };
    const query = vi.spyOn(accountDirectoryClient, 'query').mockResolvedValueOnce([user]).mockResolvedValue([{ ...user, access_control_version: 3 }]);
    const reset = vi.spyOn(accountCenterClient, 'resetPassword').mockRejectedValueOnce(new ApiHttpError(409, 'admin_version_conflict', 'stale')).mockResolvedValue({ ...receipt, operation: 'account-password-reset', resulting_access_control_version: 4 });
    render(<AccountManagementPage />);
    fireEvent.click(await screen.findByRole('button', { name: '重設密碼' }));
    fireEvent.change(screen.getByLabelText('重設密碼'), { target: { value: password } });
    fireEvent.change(screen.getByLabelText('備註（選填）'), { target: { value: '原備註' } });
    submit();
    expect(await screen.findByRole('alert')).toHaveClass('inline-alert-row');
    fireEvent.click(screen.getByRole('button', { name: '重新載入' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '確認執行' })).toBeEnabled());
    expect(query).toHaveBeenCalledTimes(2);
    expect(reset).toHaveBeenCalledOnce();
    expect(screen.getByLabelText('重設密碼')).toHaveValue(password);
    expect(screen.getByLabelText('備註（選填）')).toHaveValue('原備註');
    submit();
    await screen.findByText('帳號密碼已重設。');
    expect(reset).toHaveBeenNthCalledWith(1, 2, expect.objectContaining({ expected_version: 2 }));
    expect(reset).toHaveBeenNthCalledWith(2, 2, expect.objectContaining({ expected_version: 3, password, reason: '原備註' }));
  });

  it('reloads the account directory after a known version conflict without discarding draft or repeating mutation', async () => {
    const query = vi.spyOn(accountDirectoryClient, 'query').mockResolvedValue([]);
    const create = vi.spyOn(accountCenterClient, 'create').mockRejectedValueOnce(new ApiHttpError(409, 'admin_version_conflict', 'stale')).mockResolvedValue(receipt);
    render(<AccountManagementPage />);
    await openCreate();
    fillDraft();
    submit();
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveClass('inline-alert-row');
    expect(screen.getByRole('button', { name: '確認執行' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '重新載入' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '確認執行' })).toBeEnabled());
    expect(query).toHaveBeenCalledTimes(2);
    expect(create).toHaveBeenCalledOnce();
    expect(screen.getByLabelText('新帳號')).toHaveValue(username);
    expect(screen.getByLabelText('新密碼')).toHaveValue(password);
    submit();
    await screen.findByText('工作人員帳號已建立。');
    expect(create).toHaveBeenCalledTimes(2);
  });

  it.each([
    ['admin_account_conflict', '帳號可能已存在'],
    ['admin_version_conflict', '帳號版本已變更'],
  ])('B4-03: 帳號衝突及版本衝突分開提示 (%s)', async (code, copy) => {
    vi.spyOn(accountDirectoryClient, 'query').mockResolvedValue([]);
    vi.spyOn(accountCenterClient, 'create').mockRejectedValue(new ApiHttpError(409, code, 'synthetic details'));
    render(<AccountManagementPage />);
    await openCreate();
    fillDraft();
    submit();
    expect(await screen.findByRole('alert')).toHaveTextContent(copy);
  });
});
