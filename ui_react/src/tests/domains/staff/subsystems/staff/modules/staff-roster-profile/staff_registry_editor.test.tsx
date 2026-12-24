import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { UnsavedChangesProvider, useUnsavedNavigation } from '../../../../../../../components/UnsavedChanges';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { StaffRegistryEditor } from '../../../../../../../components/StaffRegistryEditor';
import { STAFF_PROFILE } from './fixtures/staff_profile_contract_fixtures';

const mocks = vi.hoisted(() => ({
  previewProfile: vi.fn(), applyProfile: vi.fn(), previewBank: vi.fn(), applyBank: vi.fn(),
}));
vi.mock('../../../../../../../api/staff_registry/staff_registry_client', () => ({ staffRegistryClient: mocks }));
function LeaveProbe({ leave }: { leave: () => void }) {
  const { requestLeave } = useUnsavedNavigation();
  return <button type="button" onClick={() => requestLeave(leave)}>離開名冊</button>;
}

describe('Staff registry owner editing', () => {
  beforeEach(() => {
    vi.spyOn(window, 'alert').mockImplementation(() => undefined);
    Object.values(mocks).forEach((mock) => mock.mockReset());
    mocks.previewBank.mockResolvedValue({ staff_id: STAFF_PROFILE.staff_id, current_version: STAFF_PROFILE.bank_accounts_version, operation: 'add', before: null, after: { account_id: null, bank_code: '812', branch_code: '0012', account_last4: '7890', is_primary: false, is_active: true }, preview_fingerprint: 'b'.repeat(64) });
  });
  afterEach(() => vi.restoreAllMocks());

  it('saves profile changes directly from the warning without a separate preview click', async () => {
    mocks.previewProfile.mockResolvedValue({ staff_id: 11, current_version: 2,
      before: { union_no: 'A001' }, after: { union_no: 'Ab0007' }, preview_fingerprint: 'a'.repeat(64) });
    mocks.applyProfile.mockResolvedValue({});
    let finishReadback!: () => void;
    const readback = new Promise<void>(resolve => { finishReadback = resolve; });
    const leave = vi.fn();
    function Harness() {
      const [profile, setProfile] = useState(STAFF_PROFILE);
      return <><StaffRegistryEditor profile={profile} onUpdated={async () => {
        await readback;
        setProfile({ ...STAFF_PROFILE, union_no: 'Ab0007', profile_version: 3 });
      }} /><LeaveProbe leave={leave} /></>;
    }
    render(<UnsavedChangesProvider><Harness /></UnsavedChangesProvider>);
    fireEvent.change(screen.getByLabelText('工會編號'), { target: { value: 'Ab0007' } });
    fireEvent.click(screen.getByRole('button', { name: '離開名冊' }));
    const warning = screen.getByRole('dialog', { name: '尚有未儲存的變更' });
    const save = within(warning).getByRole('button', { name: '儲存變更並離開' });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() => expect(mocks.applyProfile).toHaveBeenCalledOnce());
    expect(mocks.previewProfile).toHaveBeenCalledWith(11, { union_no: 'Ab0007' }, 2);
    expect(mocks.applyProfile).toHaveBeenCalledWith(11, { union_no: 'Ab0007' }, 2, 'a'.repeat(64), '', expect.any(String));
    expect(leave).not.toHaveBeenCalled();
    await act(async () => { finishReadback(); await readback; });
    await waitFor(() => expect(leave).toHaveBeenCalledOnce());
    expect(screen.getByLabelText('工會編號')).toHaveValue('Ab0007');
  });

  it.each(['', '   ', '設定工會編號'])('saves the profile in one click with optional notes %j', async (note) => {
    mocks.previewProfile.mockResolvedValue({ staff_id: 11, current_version: 2, before: { union_no: 'A001' }, after: { union_no: 'Ab0007' }, preview_fingerprint: 'a'.repeat(64) });
    mocks.applyProfile.mockResolvedValue({});
    const onUpdated = vi.fn();
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={onUpdated} />);
    const section = screen.getByRole('heading', { name: /編輯個人與聯絡資料/ }).closest('section')!;
    const save = within(section).getByRole('button', { name: '儲存' });
    expect(save).toBeDisabled();
    fireEvent.change(within(section).getByLabelText('工會編號'), { target: { value: 'Ab0007' } });
    const notes = within(section).getByLabelText('個人資料備註（選填）');
    expect(notes).not.toHaveAttribute('aria-required');
    fireEvent.change(notes, { target: { value: note } });
    expect(within(section).queryByRole('button', { name: '預覽變更' })).not.toBeInTheDocument();
    expect(mocks.applyProfile).not.toHaveBeenCalled();
    fireEvent.click(save);
    await within(section).findByText('個人資料已儲存。');
    expect(mocks.previewProfile).toHaveBeenCalledOnce();
    expect(mocks.applyProfile).toHaveBeenCalledWith(11, { union_no: 'Ab0007' }, 2, 'a'.repeat(64), note.trim(), expect.any(String));
    expect(window.alert).not.toHaveBeenCalled();
    expect(onUpdated).toHaveBeenCalledOnce();
  });


  it('reloads a profile after a stale apply and preserves its draft', async () => {
    const onUpdated = vi.fn();
    mocks.previewProfile.mockImplementation(async (_staffId, after, version) => ({
      staff_id: STAFF_PROFILE.staff_id, current_version: version, before: {}, after, preview_fingerprint: String(version).repeat(64),
    }));
    mocks.applyProfile.mockRejectedValueOnce(new ApiHttpError(409, 'staff_profile_stale_version', '月嫂資料版本已更新。')).mockResolvedValue({});
    function Harness() {
      const [profile, setProfile] = useState(STAFF_PROFILE);
      return <StaffRegistryEditor profile={profile} onUpdated={() => {
        onUpdated();
        setProfile({ ...STAFF_PROFILE, profile_version: STAFF_PROFILE.profile_version + 1, phone: '0900000000' });
      }} />;
    }
    render(<Harness />);
    const section = screen.getByRole('heading', { name: /編輯個人與聯絡資料/ }).closest('section')!;
    const save = within(section).getByRole('button', { name: '儲存' });
    fireEvent.change(within(section).getByLabelText('工會編號'), { target: { value: 'Ab0007' } });
    fireEvent.click(save);
    await within(section).findByText(/草稿已保留/);
    await waitFor(() => {
      expect(onUpdated).toHaveBeenCalledOnce();
      expect(mocks.applyProfile).toHaveBeenCalledTimes(1);
      expect(within(section).getByLabelText('工會編號')).toHaveValue('Ab0007');
      expect(within(section).getByLabelText('手機')).toHaveValue('0900000000');
    });
    fireEvent.click(save);
    await waitFor(() => expect(mocks.applyProfile).toHaveBeenCalledTimes(2));
    expect(mocks.previewProfile.mock.calls[1][2]).toBe(STAFF_PROFILE.profile_version + 1);
    expect(mocks.applyProfile.mock.calls[1][5]).not.toBe(mocks.applyProfile.mock.calls[0][5]);
  });


  it('reuses the same profile operation after an uncertain connection failure', async () => {
    const onUpdated = vi.fn();
    mocks.previewProfile.mockResolvedValue({ staff_id: 11, current_version: 2, before: {}, after: { union_no: 'Ab0007' }, preview_fingerprint: 'a'.repeat(64) });
    mocks.applyProfile.mockRejectedValueOnce(new Error('連線逾時')).mockResolvedValue({});
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={onUpdated} />);
    const section = screen.getByRole('heading', { name: /編輯個人與聯絡資料/ }).closest('section')!;
    const save = within(section).getByRole('button', { name: '儲存' });
    fireEvent.change(within(section).getByLabelText('工會編號'), { target: { value: 'Ab0007' } });
    fireEvent.click(save);
    expect(await within(section).findByRole('alert')).toHaveTextContent('連線逾時');
    expect(onUpdated).not.toHaveBeenCalled();
    fireEvent.click(save);
    await within(section).findByText('個人資料已儲存。');
    expect(mocks.previewProfile).toHaveBeenCalledOnce();
    expect(mocks.applyProfile.mock.calls[1]).toEqual(mocks.applyProfile.mock.calls[0]);
  });

  it('keeps the draft and prevents apply when the union number is duplicated', async () => {
    mocks.previewProfile.mockRejectedValue(new Error('此工會編號已被使用，請輸入其他編號。'));
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={vi.fn()} />);
    const section = screen.getByRole('heading', { name: /編輯個人與聯絡資料/ }).closest('section')!;
    fireEvent.change(within(section).getByLabelText('工會編號'), { target: { value: 'B002' } });
    fireEvent.click(within(section).getByRole('button', { name: '儲存' }));
    await within(section).findByText('此工會編號已被使用，請輸入其他編號。');
    expect(within(section).getByLabelText('工會編號')).toHaveValue('B002');
    expect(within(section).getByRole('button', { name: '儲存' })).toBeEnabled();
    expect(mocks.applyProfile).not.toHaveBeenCalled();
  });

  it.each(['', '   ', '本人提供新帳戶'])('saves the bank in one click with optional notes %j and keeps business fields required', async (note) => {
    mocks.applyBank.mockResolvedValue({});
    const updated = vi.fn();
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={updated} />);
    const bank = screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section')!;
    const save = within(bank).getByRole('button', { name: '儲存' });
    expect(save).toBeDisabled();
    expect(mocks.previewBank).not.toHaveBeenCalled();
    fireEvent.change(within(bank).getByLabelText('銀行代碼'), { target: { value: '812' } });
    fireEvent.change(within(bank).getByLabelText('分行代碼'), { target: { value: '0012' } });
    fireEvent.change(within(bank).getByLabelText('完整新帳號'), { target: { value: '1234567890' } });
    fireEvent.change(within(bank).getByLabelText('備註（選填）'), { target: { value: note } });
    expect(save).toBeEnabled();
    expect(within(bank).queryByRole('button', { name: '預覽變更' })).not.toBeInTheDocument();
    fireEvent.click(save);
    await waitFor(() => expect(mocks.applyBank).toHaveBeenCalledOnce());
    expect(mocks.applyBank.mock.calls[0][4]).toBe(note.trim());
    expect(mocks.previewBank).toHaveBeenCalledOnce();
    expect(updated).toHaveBeenCalledOnce();
    expect(window.alert).not.toHaveBeenCalled();
  });

  it('clears the complete bank account after an uncertain result and prevents duplicate in-flight apply', async () => {
    let rejectApply: (error: Error) => void = () => undefined;
    mocks.applyBank.mockImplementation(() => new Promise((_, reject) => { rejectApply = reject; }));
    const onUpdated = vi.fn().mockResolvedValue(undefined);
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={onUpdated} />);
    const bank = screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section') as HTMLElement;

    fireEvent.change(within(bank).getByLabelText('銀行代碼'), { target: { value: '812' } });
    fireEvent.change(within(bank).getByLabelText('分行代碼'), { target: { value: '0012' } });
    const account = within(bank).getByLabelText('完整新帳號');
    expect(account).toHaveAttribute('type', 'text');
    fireEvent.change(account, { target: { value: '1234567890' } });
    fireEvent.change(within(bank).getByLabelText('備註（選填）'), { target: { value: '本人提供新帳戶' } });
    const apply = within(bank).getByRole('button', { name: '儲存' });
    fireEvent.click(apply);
    fireEvent.click(apply);
    await waitFor(() => expect(mocks.applyBank).toHaveBeenCalledTimes(1));
    expect(mocks.applyBank.mock.calls[0][5]).toMatch(/^staff-bank-/);
    rejectApply(new Error('連線中斷，結果未知'));
    await waitFor(() => expect(account).toHaveValue(''));
    expect(onUpdated).toHaveBeenCalledTimes(1);
    expect(screen.queryByDisplayValue('1234567890')).not.toBeInTheDocument();
  });


  it.each([true, false])('retains sibling drafts when a bank save succeeds=%s and rereads the same staff', async success => {
    if (success) mocks.applyBank.mockResolvedValue({});
    else mocks.applyBank.mockRejectedValue(new Error('銀行更正尚未確認'));
    function Harness() {
      const [profile, setProfile] = useState(STAFF_PROFILE);
      return <StaffRegistryEditor profile={profile} onUpdated={() => setProfile({
        ...STAFF_PROFILE, bank_accounts_version: STAFF_PROFILE.bank_accounts_version + (success ? 1 : 0),
      })} />;
    }
    render(<Harness />);
    fireEvent.change(screen.getByLabelText('工會編號'), { target: { value: 'A-draft' } });
    const bank = screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section')!;
    fireEvent.change(within(bank).getByLabelText('銀行代碼'), { target: { value: '812' } });
    fireEvent.change(within(bank).getByLabelText('分行代碼'), { target: { value: '0012' } });
    fireEvent.change(within(bank).getByLabelText('完整新帳號'), { target: { value: '1234567890' } });
    fireEvent.click(within(bank).getByRole('button', { name: '儲存' }));
    await within(bank).findByText(/完整帳號已/);
    expect(within(bank).getByLabelText('完整新帳號')).toHaveValue('');
    await waitFor(() => expect(screen.getByLabelText('工會編號')).toHaveValue('A-draft'));
  });

  it('shows the specific bank preview conflict without applying or retaining the full account input', async () => {
    const message = '此帳號已存在於系統（包含已停用帳戶），請核對銀行帳戶後選擇更換或其他帳號。';
    mocks.previewBank.mockRejectedValueOnce(new ApiHttpError(409, 'staff_bank_account_collision', message));
    const updated = vi.fn().mockResolvedValue(undefined);
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={updated} />);
    const bank = screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section')!;
    fireEvent.change(within(bank).getByLabelText('銀行代碼'), { target: { value: '812' } });
    fireEvent.change(within(bank).getByLabelText('分行代碼'), { target: { value: '0012' } });
    fireEvent.change(within(bank).getByLabelText('完整新帳號'), { target: { value: '1234567890' } });
    fireEvent.click(within(bank).getByRole('button', { name: '儲存' }));
    expect(await within(bank).findByRole('alert')).toHaveTextContent(message);
    expect(within(bank).getByLabelText('完整新帳號')).toHaveValue('');
    expect(mocks.applyBank).not.toHaveBeenCalled();
    expect(updated).toHaveBeenCalledOnce();
  });

  it.each([
    [3, false, true],
    [4, false, false],
    [4, true, true],
  ])('sends the selected account primary flag when replacing %s (toggle=%s)', async (id, toggle, expectedPrimary) => {
    mocks.applyBank.mockResolvedValue({});
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={vi.fn()} />);
    const bank = within(screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section')!);
    fireEvent.change(bank.getByLabelText('動作'), { target: { value: 'replace' } });
    fireEvent.change(bank.getByLabelText('帳戶'), { target: { value: String(id) } });
    const checkbox = bank.getByRole('checkbox');
    if (id === 3) expect(checkbox).toBeChecked();
    else expect(checkbox).not.toBeChecked();
    if (toggle) fireEvent.click(checkbox);
    fireEvent.change(bank.getByLabelText('銀行代碼'), { target: { value: '812' } });
    fireEvent.change(bank.getByLabelText('分行代碼'), { target: { value: '0012' } });
    fireEvent.change(bank.getByLabelText('完整新帳號'), { target: { value: '1234567890' } });
    fireEvent.click(bank.getByRole('button', { name: '儲存' }));
    const command = { operation: 'replace', account_id: id, bank_code: '812', branch_code: '0012', account_no: '1234567890', is_primary: expectedPrimary };
    expect(mocks.previewBank).toHaveBeenCalledWith(STAFF_PROFILE.staff_id, command, STAFF_PROFILE.bank_accounts_version);
    await bank.findByText(/銀行帳戶已儲存/);
    expect(mocks.applyBank).toHaveBeenCalledWith(STAFF_PROFILE.staff_id, command, STAFF_PROFILE.bank_accounts_version, 'b'.repeat(64), '', expect.any(String));
  });

  it('clears a pending successor when switching the deactivate target before saving', async () => {
    mocks.applyBank.mockResolvedValue({});
    const profile = { ...STAFF_PROFILE, bank_accounts: STAFF_PROFILE.bank_accounts.map(account => ({ ...account, is_active: true })) };
    render(<StaffRegistryEditor profile={profile} onUpdated={vi.fn()} />);
    const bank = within(screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section')!);
    fireEvent.change(bank.getByLabelText('動作'), { target: { value: 'deactivate' } });
    fireEvent.change(bank.getByLabelText('帳戶'), { target: { value: '3' } });
    const successor = bank.getByLabelText('主要帳戶接替者（需要時）');
    fireEvent.change(successor, { target: { value: '4' } });
    fireEvent.change(bank.getByLabelText('帳戶'), { target: { value: '4' } });
    expect(successor).toHaveValue('');
    fireEvent.click(bank.getByRole('button', { name: '儲存' }));
    const command = { operation: 'deactivate', account_id: 4 };
    await bank.findByText(/銀行帳戶已儲存/);
    expect(mocks.previewBank).toHaveBeenCalledWith(profile.staff_id, command, profile.bank_accounts_version);
    expect(mocks.applyBank).toHaveBeenCalledWith(profile.staff_id, command, profile.bank_accounts_version, 'b'.repeat(64), '', expect.any(String));
  });

  it('clears target and successor after a successful deactivation and disables repeated save', async () => {
    mocks.applyBank.mockResolvedValue({});
    const profile = { ...STAFF_PROFILE, bank_accounts: STAFF_PROFILE.bank_accounts.map(account => ({ ...account, is_active: true })) };
    render(<StaffRegistryEditor profile={profile} onUpdated={vi.fn()} />);
    const bank = within(screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section')!);
    fireEvent.change(bank.getByLabelText('動作'), { target: { value: 'deactivate' } });
    fireEvent.change(bank.getByLabelText('帳戶'), { target: { value: '3' } });
    fireEvent.change(bank.getByLabelText('主要帳戶接替者（需要時）'), { target: { value: '4' } });
    const save = bank.getByRole('button', { name: '儲存' });
    fireEvent.click(save);
    await bank.findByText(/銀行帳戶已儲存/);
    expect(mocks.applyBank).toHaveBeenCalledOnce();
    expect(bank.getByLabelText('帳戶')).toHaveValue('');
    expect(bank.getByLabelText('主要帳戶接替者（需要時）')).toHaveValue('');
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(mocks.applyBank).toHaveBeenCalledOnce();
  });

  it('retains same-staff bank and personal drafts but resets bank data when changing staff', () => {
    const onUpdated = vi.fn();
    const { rerender } = render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={onUpdated} />);
    const bank = within(screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section')!);
    fireEvent.change(bank.getByLabelText('動作'), { target: { value: 'replace' } });
    fireEvent.change(bank.getByLabelText('帳戶'), { target: { value: '3' } });
    fireEvent.change(bank.getByLabelText('銀行代碼'), { target: { value: '812' } });
    fireEvent.change(bank.getByLabelText('分行代碼'), { target: { value: '0012' } });
    fireEvent.change(bank.getByLabelText('完整新帳號'), { target: { value: '1234567890' } });
    fireEvent.change(bank.getByLabelText('備註（選填）'), { target: { value: '本次更換' } });
    fireEvent.change(screen.getByLabelText('工會編號'), { target: { value: 'A-draft' } });
    rerender(<StaffRegistryEditor profile={{ ...STAFF_PROFILE }} onUpdated={onUpdated} />);
    expect(bank.getByLabelText('動作')).toHaveValue('replace');
    expect(bank.getByLabelText('帳戶')).toHaveValue('3');
    expect(bank.getByLabelText('完整新帳號')).toHaveValue('1234567890');
    expect(screen.getByLabelText('工會編號')).toHaveValue('A-draft');
    rerender(<StaffRegistryEditor profile={{ ...STAFF_PROFILE, staff_id: 12, union_no: 'B002' }} onUpdated={onUpdated} />);
    expect(bank.getByLabelText('動作')).toHaveValue('add');
    expect(bank.getByLabelText('銀行代碼')).toHaveValue('');
    expect(bank.getByLabelText('分行代碼')).toHaveValue('');
    expect(bank.getByLabelText('完整新帳號')).toHaveValue('');
    expect(bank.getByLabelText('備註（選填）')).toHaveValue('');
    expect(bank.getByRole('checkbox')).not.toBeChecked();
    expect(bank.getByRole('button', { name: '儲存' })).toBeDisabled();
    expect(screen.getByLabelText('工會編號')).toHaveValue('B002');
    fireEvent.change(bank.getByLabelText('動作'), { target: { value: 'deactivate' } });
    expect(bank.getByLabelText('帳戶')).toHaveValue('');
    expect(bank.getByLabelText('主要帳戶接替者（需要時）')).toHaveValue('');
    expect(mocks.previewBank).not.toHaveBeenCalled();
  });

  it('does not surface the retired resume section or its upload and download controls', () => {
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={vi.fn()} />);
    expect(screen.queryByRole('heading', { name: '月嫂履歷 PDF' })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('選擇 PDF')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '下載目前履歷' })).not.toBeInTheDocument();
  });

  it('displays full bank account number in account selection when available', () => {
    const profileWithAccountNo = {
      ...STAFF_PROFILE,
      bank_accounts: [
        { account_id: 3, bank_code: '812', branch_code: '0012', account_no: '81230011223344', account_last4: '3344', is_primary: true, is_active: true },
      ],
    };
    render(<StaffRegistryEditor profile={profileWithAccountNo} onUpdated={vi.fn()} />);
    const bankSection = screen.getByRole('heading', { name: /管理銀行帳戶/ }).closest('section') as HTMLElement;
    fireEvent.change(within(bankSection).getByLabelText('動作'), { target: { value: 'replace' } });
    expect(within(bankSection).getByRole('combobox', { name: '帳戶' })).toHaveTextContent('帳號 81230011223344');
  });
  it('shows real profile changes while keeping complete bank input out of the leave warning', async () => {
    const leave = vi.fn();
    render(<UnsavedChangesProvider><StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={vi.fn()} /><LeaveProbe leave={leave} /></UnsavedChangesProvider>);
    fireEvent.change(screen.getByLabelText('姓名'), { target: { value: '合成人員' } });
    const account = '0000111122223333';
    fireEvent.change(screen.getByLabelText('完整新帳號'), { target: { value: account } });
    fireEvent.click(screen.getByRole('button', { name: '離開名冊' }));
    const warning = screen.getByRole('dialog', { name: '尚有未儲存的變更' });
    expect(within(warning).getByRole('cell', { name: STAFF_PROFILE.name! })).toBeInTheDocument();
    expect(within(warning).getByRole('cell', { name: '合成人員' })).toBeInTheDocument();
    expect(warning).toHaveTextContent('新帳號已輸入（不顯示內容）');
    expect(warning).not.toHaveTextContent(account);
    expect(mocks.applyProfile).not.toHaveBeenCalled(); expect(mocks.applyBank).not.toHaveBeenCalled();
    fireEvent.click(within(warning).getByRole('button', { name: '繼續編輯' }));
    expect(screen.getByLabelText('完整新帳號')).toHaveValue(account);
    expect(leave).not.toHaveBeenCalled();
  });

});

describe('staff mutation scope isolation', () => {
  beforeEach(() => Object.values(mocks).forEach(mock => mock.mockReset()));
  it.each(['profile', 'bank'])('synchronously coalesces two %s save clicks before render', async kind => {
    mocks.previewProfile.mockResolvedValue({ staff_id: 11, current_version: 2, before: {}, after: {}, preview_fingerprint: 'a'.repeat(64) });
    mocks.previewBank.mockResolvedValue({ staff_id: 11, current_version: 2, preview_fingerprint: 'b'.repeat(64) });
    mocks.applyProfile.mockResolvedValue({});
    mocks.applyBank.mockResolvedValue({});
    render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={vi.fn()} />);
    const section = within(screen.getByRole('heading', {name:kind === 'profile' ? /編輯個人與聯絡資料/ : /管理銀行帳戶/}).closest('section')!);
    if (kind === 'profile') fireEvent.change(section.getByLabelText('工會編號'), {target:{value:'A007'}});
    else for (const [label,value] of [['銀行代碼','812'],['分行代碼','0012'],['完整新帳號','123456']]) fireEvent.change(section.getByLabelText(label),{target:{value}});
    const save = section.getByRole('button',{name:'儲存'});
    await act(async () => {
      save.dispatchEvent(new MouseEvent('click',{bubbles:true}));
      save.dispatchEvent(new MouseEvent('click',{bubbles:true}));
    });
    expect(kind === 'profile' ? mocks.previewProfile : mocks.previewBank).toHaveBeenCalledOnce();
    expect(kind === 'profile' ? mocks.applyProfile : mocks.applyBank).toHaveBeenCalledOnce();
  });
  it('clears previous staff notes/errors and ignores old profile preview after staff changes', async () => {
    let resolve!: (value: unknown) => void;
    mocks.previewProfile.mockReturnValueOnce(new Promise(r => { resolve = r; }));
    const updated = vi.fn();
    const { rerender } = render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={updated} />);
    const section = within(screen.getByRole('heading', {name: /編輯個人與聯絡資料/}).closest('section')!);
    fireEvent.change(section.getByLabelText('工會編號'), { target: { value: 'old-draft' } });
    fireEvent.change(section.getByLabelText('個人資料備註（選填）'), { target: {value:'old-note'} });
    fireEvent.click(section.getByRole('button', {name:'儲存'}));
    rerender(<StaffRegistryEditor profile={{...STAFF_PROFILE, staff_id: 12, union_no:'B012'}} onUpdated={updated} />);
    expect(section.getByLabelText('工會編號')).toHaveValue('B012');
    expect(section.getByLabelText('個人資料備註（選填）')).toHaveValue('');
    await act(async () => resolve({staff_id:11,current_version:2,before:{},after:{},preview_fingerprint:'a'.repeat(64)}));
    expect(mocks.applyProfile).not.toHaveBeenCalled();
    expect(updated).not.toHaveBeenCalled();
    expect(section.queryByText('個人資料已儲存。')).not.toBeInTheDocument();
  });
  it('ignores old bank apply receipt without altering new staff inputs', async () => {
    mocks.previewBank.mockResolvedValue({staff_id:11,current_version:2,preview_fingerprint:'b'.repeat(64)});
    let resolve!: (value: unknown) => void;
    mocks.applyBank.mockReturnValueOnce(new Promise(r => { resolve = r; }));
    const updated = vi.fn();
    const { rerender } = render(<StaffRegistryEditor profile={STAFF_PROFILE} onUpdated={updated} />);
    const bank = within(screen.getByRole('heading',{name:/管理銀行帳戶/}).closest('section')!);
    for (const [label,value] of [['銀行代碼','812'],['分行代碼','0012'],['完整新帳號','123456']]) fireEvent.change(bank.getByLabelText(label),{target:{value}});
    fireEvent.click(bank.getByRole('button',{name:'儲存'}));
    await waitFor(()=>expect(mocks.applyBank).toHaveBeenCalledOnce());
    rerender(<StaffRegistryEditor profile={{...STAFF_PROFILE,staff_id:12}} onUpdated={updated} />);
    fireEvent.change(bank.getByLabelText('完整新帳號'),{target:{value:'987654'}});
    await act(async()=>resolve({}));
    expect(updated).not.toHaveBeenCalled();
    expect(bank.getByLabelText('完整新帳號')).toHaveValue('987654');
    expect(bank.queryByText(/銀行帳戶已儲存/)).not.toBeInTheDocument();
  });
});
