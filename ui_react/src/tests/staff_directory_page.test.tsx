/**
 * File: staff_directory_page.test.tsx
 * Description: 驗證 StaffPage 摘要、跨頁搜尋、stale guard、empty/error 與 Drawer。
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { staffDirectoryClient } from '../api/staff_directory/staff_directory_client';
import { staffLifecycleClient } from '../api/staff_lifecycle/staff_lifecycle_client';
import { staffQualificationMasterClient } from '../api/staff/qualification_master_client';
import { StaffPage } from '../pages/StaffPage';
import {
  STAFF_PAGE_ONE,
  STAFF_PAGE_TWO,
} from './fixtures/staff/staff_directory_contract_fixtures';
import { STAFF_LIFECYCLE_VIEW } from './fixtures/staff/staff_lifecycle_contract_fixtures';
import { STAFF_QUALIFICATION_MASTER } from './fixtures/staff/staff_qualification_contract_fixtures';
import { STAFF_PROFILE } from './domains/staff/subsystems/staff/modules/staff-roster-profile/fixtures/staff_profile_contract_fixtures';

describe('StaffPage directory presentation', () => {
  beforeEach(() => {
    vi.spyOn(staffDirectoryClient, 'queryPage').mockImplementation((params) => (
      Promise.resolve(params?.afterId ? STAFF_PAGE_TWO : STAFF_PAGE_ONE)
    ));
    vi.spyOn(staffDirectoryClient, 'resetPagination').mockImplementation(() => undefined);
    vi.spyOn(staffLifecycleClient, 'query').mockResolvedValue(STAFF_LIFECYCLE_VIEW);
    vi.spyOn(staffQualificationMasterClient, 'query').mockResolvedValue(STAFF_QUALIFICATION_MASTER);
  });

  it('downloads the unfiltered workbook from both roster tabs', async () => {
    const blob = new Blob(['workbook fixture']);
    const download = vi.spyOn(staffDirectoryClient, 'downloadStaffRoster').mockResolvedValue({ blob, filename: 'staff-roster.xlsx' });
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const create = vi.fn((_blob: Blob) => 'blob:staff-roster-fixture');
    const revoke = vi.fn();
    vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: create, revokeObjectURL: revoke }));
    try {
      render(<StaffPage />);
      await screen.findByRole('table', { name: '月嫂名冊清單' });
      fireEvent.change(screen.getByRole('textbox', { name: '即時搜尋月嫂' }), { target: { value: '完全不符' } });
      fireEvent.click(screen.getByRole('button', { name: '匯出月嫂名冊' }));
      await waitFor(() => expect(revoke).toHaveBeenCalledTimes(1));
      fireEvent.click(screen.getByRole('tab', { name: '已退役月嫂' }));
      expect(screen.getByRole('tab', { name: '已退役月嫂' })).toHaveAttribute('aria-selected', 'true');
      fireEvent.click(screen.getByRole('button', { name: '匯出月嫂名冊' }));
      await waitFor(() => expect(revoke).toHaveBeenCalledTimes(2));
      expect(download.mock.calls).toEqual([[], []]);
      expect(click.mock.instances.map((anchor) => (anchor as HTMLAnchorElement).download)).toEqual(['staff-roster.xlsx', 'staff-roster.xlsx']);
      expect(create.mock.calls).toEqual([[blob], [blob]]);
    } finally {
      vi.unstubAllGlobals();
      download.mockRestore();
      click.mockRestore();
    }
  });

  it('disables duplicate requests and shows a download error', async () => {
    let rejectRequest!: (error: Error) => void;
    const download = vi.spyOn(staffDirectoryClient, 'downloadStaffRoster').mockReturnValue(
      new Promise((_resolve, reject) => { rejectRequest = reject; }),
    );
    try {
      render(<StaffPage />);
      fireEvent.click(screen.getByRole('button', { name: '匯出月嫂名冊' }));
      const loading = screen.getByRole('button', { name: '匯出中…' });
      expect(loading).toBeDisabled();
      fireEvent.click(loading);
      expect(download).toHaveBeenCalledTimes(1);
      await act(async () => { rejectRequest(new Error('月嫂名冊匯出測試失敗')); });
      expect(screen.getByRole('alert')).toHaveTextContent('月嫂名冊匯出測試失敗');
      expect(screen.getByRole('button', { name: '匯出月嫂名冊' })).toBeEnabled();
    } finally {
      download.mockRestore();
    }
  });

  it('renders server summary values without unsupported placeholders', async () => {
    render(<StaffPage />);

    expect(screen.getByText(/正在載入服務人員摘要名冊/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());
    expect(screen.getByRole('table', { name: '月嫂名冊清單' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '公會編號' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: 'A001' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: '09********' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: '大學' })).toBeInTheDocument();
    expect(screen.getByText('服務人員摘要 #12')).toBeInTheDocument();
    expect(screen.getByText('目前已載入 3 位服務人員')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '🟢 在職中' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '🏖️ 請長假' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '⏸️ 暫停接案' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '⚪ 已退役' })).not.toBeInTheDocument();
    expect(screen.queryByText(/未開放|後端.*提供|unavailable|資料待補/)).not.toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: '辦理退役／復職' })[0]).toBeEnabled();
    expect(document.querySelector('[data-control-id="staff.row.11"]')).toBeVisible();
    expect(screen.queryByRole('article')).not.toBeInTheDocument();
  });

  it('shows the complete personal, contact and bank master without requesting every profile', async () => {
    vi.mocked(staffDirectoryClient.queryPage).mockResolvedValue({ items: [{
      ...STAFF_PAGE_ONE.items[0], profile: { ...STAFF_PROFILE, bank_accounts: [
        { ...STAFF_PROFILE.bank_accounts[0], account_no: '123456789012' },
        STAFF_PROFILE.bank_accounts[1],
      ] }, service_profile: { ...STAFF_QUALIFICATION_MASTER.service_profile,
        service_regions:[{value:'北區',detail:'交通需先確認'}],
        cooking_skills:[{value:'其他',detail:'家常菜'}],
      },
    }], next_cursor:null });
    render(<StaffPage />);
    await screen.findByRole('table', { name:'月嫂名冊清單' });
    for (const label of ['登錄日期','身分證','生日','市話','分機','Email','縣市','郵遞區號','地址','緊急聯絡人','緊急聯絡電話','行政註記','銀行代碼','分行代碼','銀行帳號','主要帳戶','帳戶狀態']) {
      expect(screen.getByRole('columnheader', { name:label })).toBeInTheDocument();
    }
    expect(screen.getByRole('cell', { name:'A123456789' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name:'staff@example.test' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name:'北區測試路 1 號' })).toBeInTheDocument();
    const bank = screen.getByText('123456789012').closest('td')!;
    expect(within(bank).getByText('末四碼 1098')).toBeInTheDocument();
    expect(screen.getByRole('table').querySelectorAll('tbody tr')).toHaveLength(1);
    expect(staffDirectoryClient.queryPage).toHaveBeenCalledTimes(1);
    expect(staffDirectoryClient.queryPage).toHaveBeenCalledWith({pageSize:200,includeProfile:true,lifecycleState:'active'},expect.objectContaining({signal:expect.any(AbortSignal)}));
    for (const label of ['最多照顧寶寶數','可承接區域','可承接時段','下廚能力','交通方式','週間服務／排休','特殊節日意願','可承接胎數']) {
      expect(screen.getByRole('columnheader', {name:label})).toBeInTheDocument();
    }
    expect(screen.getByRole('cell', {name:'2 位'})).toBeInTheDocument();
    expect(screen.getByRole('cell', {name:/北區.*交通需先確認/})).toBeInTheDocument();
    expect(screen.getByRole('cell', {name:/其他.*家常菜/})).toBeInTheDocument();
    expect(screen.getByRole('cell', {name:'機車'})).toBeInTheDocument();
  });

  it('opens summary drawer without another query', async () => {
    render(<StaffPage />);
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());
    fireEvent.click(screen.getAllByRole('button', { name: /查看 .* 的詳情/ })[0]);

    const drawer = screen.getByText(/月嫂詳情 — A001 去敏人員甲/).closest('.drawer-container');
    expect(drawer).not.toBeNull();
    expect(within(drawer as HTMLElement).getByText('公會編號：A001')).toBeInTheDocument();
    expect(drawer).toHaveTextContent('聯絡電話：09********');
    await waitFor(() => expect(within(drawer as HTMLElement).getAllByText('在職').length).toBeGreaterThan(0));
    expect(within(drawer as HTMLElement).getByRole('heading', { name: /接案狀態管理/ })).toBeInTheDocument();
    expect(screen.queryByLabelText('查詢服務人員')).not.toBeInTheDocument();
    expect(staffDirectoryClient.queryPage).toHaveBeenCalledTimes(2);
  });

  it('shows a clearable empty state when the loaded directory has no search match', async () => {
    render(<StaffPage />);
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());

    fireEvent.change(screen.getByLabelText('即時搜尋月嫂'), { target: { value: '不存在的人員' } });
    await waitFor(() => expect(screen.getByText('找不到符合「不存在的人員」的服務人員。')).toBeInTheDocument());
    expect(screen.queryByRole('table')).not.toBeInTheDocument();

    fireEvent.click(screen.getAllByRole('button', { name: '清除搜尋' })[0]);
    expect(screen.getByText('去敏人員甲')).toBeInTheDocument();
  });

  it('搜尋時續讀 cursor，能找到初始頁面以外的人員', async () => {
    render(<StaffPage />);
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());

    fireEvent.change(screen.getByLabelText('即時搜尋月嫂'), { target: { value: '去敏人員乙' } });

    await waitFor(() => expect(screen.getByText('去敏人員乙')).toBeInTheDocument());
    expect(staffDirectoryClient.queryPage).toHaveBeenCalledWith(
      { pageSize: 200, afterId: 12, includeProfile:true, lifecycleState: 'active' },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it('searches union numbers across pages and opens a row with the keyboard', async () => {
    render(<StaffPage />);
    await screen.findByRole('cell', { name: 'A001' });
    fireEvent.change(screen.getByLabelText('即時搜尋月嫂'), { target: { value: 'B002' } });
    await screen.findByRole('cell', { name: 'B002' });
    const row = screen.getByRole('row', { name: '開啟 去敏人員乙 的詳情' });
    fireEvent.keyDown(row, { key: 'Enter' });
    expect(screen.getByText('月嫂詳情 — B002 去敏人員乙')).toBeInTheDocument();
    expect(screen.getByText('公會編號：B002')).toBeInTheDocument();
  });

  it('較舊搜尋回應不會覆蓋較新的查詢結果', async () => {
    let resolveStale: ((value: typeof STAFF_PAGE_TWO) => void) | undefined;
    vi.mocked(staffDirectoryClient.queryPage).mockReset()
      .mockResolvedValueOnce({ ...STAFF_PAGE_ONE, next_cursor: null })
      .mockImplementationOnce(() => new Promise((resolve) => { resolveStale = resolve; }))
      .mockResolvedValueOnce(STAFF_PAGE_ONE)
      .mockResolvedValueOnce(STAFF_PAGE_TWO);
    render(<StaffPage />);
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());

    fireEvent.change(screen.getByLabelText('即時搜尋月嫂'), { target: { value: '過期結果' } });
    await waitFor(() => expect(staffDirectoryClient.queryPage).toHaveBeenCalledTimes(2));
    fireEvent.change(screen.getByLabelText('即時搜尋月嫂'), { target: { value: '去敏人員乙' } });
    await waitFor(() => expect(screen.getByText('去敏人員乙')).toBeInTheDocument());

    await act(async () => {
      resolveStale?.({ items: [{ id: 99, name: '過期結果', phone: null, education: null }], next_cursor: null });
      await Promise.resolve();
    });
    expect(screen.queryByText('過期結果')).not.toBeInTheDocument();
    expect(screen.getByText('去敏人員乙')).toBeInTheDocument();
  });

  it('renders explicit empty and error states', async () => {
    vi.mocked(staffDirectoryClient.queryPage).mockResolvedValueOnce({
      items: [],
      next_cursor: null,
    });
    const empty = render(<StaffPage />);
    await waitFor(() => expect(screen.getByText(/目前沒有現役月嫂/)).toBeInTheDocument());
    empty.unmount();

    vi.mocked(staffDirectoryClient.queryPage).mockRejectedValueOnce(new Error('typed failure'));
    render(<StaffPage />);
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('typed failure'));
    fireEvent.click(screen.getByRole('button', { name: '重試名冊查詢' }));
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());
  });
});
