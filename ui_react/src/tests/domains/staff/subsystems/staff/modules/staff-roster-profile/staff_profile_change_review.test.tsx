import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { StaffProfileChangeReview } from '../../../../../../../components/StaffProfileChangeReview';
import { StaffWebProfileManagement } from '../../../../../../../components/StaffWebProfileManagement';

const { get, post, listNotifications } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), listNotifications: vi.fn() }));
vi.mock('../../../../../../../api/shared/transport', () => ({ transport: { get, post } }));
vi.mock('../../../../../../../api/line_notifications/notification_tasks_client', () => ({
  notificationTasksClient: { list: listNotifications },
  notificationOptions: () => ({ token: 'test-session' }),
  notifyNotificationTasksChanged: vi.fn(),
}));

it('requires a fresh read after an approval error and hides actions on a terminal conflict', async () => {
  get.mockResolvedValueOnce({ data: {
    id: 3, staff_id: 7, version: 1, status: 'pending',
    changes: { bank: { before: { account_last4: '0001' }, after: { account_last4: '0002' } } },
  } }).mockResolvedValueOnce({ data: {
    id: 3, staff_id: 7, version: 3, status: 'conflict', changes: null,
  } });
  post.mockRejectedValueOnce(new Error('資料或申請已更新，請重新讀取。'));

  render(<StaffProfileChangeReview requestId={3} />);
  expect(await screen.findByText('0002')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: '核准整張申請' })).toHaveClass('staff-primary-btn');
  expect(screen.getByRole('button', { name: '退回整張申請' })).toHaveClass('staff-secondary-btn');
  fireEvent.click(screen.getByRole('button', { name: '核准整張申請' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('請重新讀取');
  expect(screen.getByRole('button', { name: '核准整張申請' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '退回整張申請' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '重新讀取' })).toHaveClass('staff-secondary-btn');
  fireEvent.click(screen.getByRole('button', { name: '重新讀取' }));
  expect(await screen.findByText(/正式資料已變更/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '核准整張申請' })).not.toBeInTheDocument();
  expect(screen.getByRole('link', { name: '返回通知事項' })).toHaveAttribute('href', '#notifications');
});

it('requests the published receipt after approving a web photo and waits for confirmation', async () => {
  const file = 'cf_' + 'a'.repeat(32);
  const photo = {
    template_item_id: 2, template_version: 1, original_file_id: file,
    crop_file_id: null, expiry_date: '2027-03-01', entry_id: null, entry_version: null,
  };
  const pending = {
    id: 3, staff_id: 7, version: 1, status: 'pending', changes: { web_contents: [photo] },
  };
  const approved = { ...pending, version: 3, status: 'approved', changes: null };
  let lookup: { data: unknown } = { data: pending };
  get.mockImplementation(async path => {
    if (path.endsWith('/templates')) return { data: [{
      item_id: 2, version: 1, name: '健康檢查', category: 'other', display_order: 1,
      reminder_enabled: true, reminder_lead: { months: 1, days: 0 },
    }] };
    if (path.includes('/web-photos/')) return new Blob(['photo'], { type: 'image/png' });
    return lookup;
  });
  post.mockResolvedValueOnce({ data: approved });
  const url = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:review-photo');
  const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});

  const view = render(<StaffProfileChangeReview requestId={3} />);
  try {
    expect(await screen.findByRole('heading', { name: '健康檢查 · 第 1 張' })).toBeInTheDocument();
    expect(screen.getByText('到期日 2027-03-01')).toBeInTheDocument();
    lookup = { data: approved };
    fireEvent.click(screen.getByRole('button', { name: '核准整張申請並發布照片' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('尚未確認');
    expect(screen.queryByText('整張申請已核准，照片已發布', { exact: false })).not.toBeInTheDocument();

    const confirmed = { ...approved, publications: [{ entry_id: 9, version: 1, template_item_id: 2, file_id: file }] };
    lookup = { data: confirmed };
    fireEvent.click(screen.getByRole('button', { name: '重新讀取' }));
    await waitFor(() => expect(screen.getByText('整張申請已核准，照片已發布', { exact: false })).toBeInTheDocument());
  } finally {
    view.unmount();
    url.mockRestore();
    revoke.mockRestore();
  }
});

it('displays staff union_no and name in review header and falls back when absent', async () => {
  get
    .mockResolvedValueOnce({
      data: {
        id: 5,
        staff_id: 2,
        staff_union_no: 'E002',
        staff_name: '林美玲',
        version: 1,
        status: 'pending',
        changes: { bank: { before: { account_last4: '0001' }, after: { account_last4: '0002' } } },
      },
    })
    .mockResolvedValueOnce({
      data: {
        id: 6,
        staff_id: 9,
        staff_union_no: null,
        staff_name: null,
        version: 1,
        status: 'pending',
        changes: { bank: { before: { account_last4: '0003' }, after: { account_last4: '0004' } } },
      },
    });

  const first = render(<StaffProfileChangeReview requestId={5} returnToWeb />);
  expect(await screen.findByText('E002')).toBeInTheDocument();
  expect(screen.getByText('林美玲')).toBeInTheDocument();
  expect(screen.getByRole('link', { name: '返回照片審核' })).toHaveAttribute('href', '#staff?tab=web&view=review');
  first.unmount();

  render(<StaffProfileChangeReview requestId={6} />);
  expect(await screen.findByText('月嫂 #9')).toBeInTheDocument();
});

it('renders pending web profile applications with union badge, name and styled review link', async () => {
  listNotifications.mockResolvedValueOnce({
    items: [
      {
        id: 'staff_profile:11',
        source: 'staff_profile',
        group: 'review',
        title: '月嫂資料異動待審核',
        summary: '月嫂已提出資料異動。',
        reason: '請核對異動前後內容。',
        reference_id: 11,
        person: 'E002 林美玲',
        expected_version: 1,
      },
      {
        id: 'staff_profile:12',
        source: 'staff_profile',
        group: 'review',
        title: '月嫂資料異動待審核',
        summary: '月嫂已提出資料異動。',
        reason: '請核對異動前後內容。',
        reference_id: 12,
        person: '月嫂 #9',
        expected_version: 1,
      },
    ],
    next_cursor: null,
  });

  render(<StaffWebProfileManagement initialTab="review" />);
  const list = await screen.findByRole('list');
  const items = within(list).getAllByRole('listitem');
  expect(items).toHaveLength(2);
  expect(within(items[0]).getByText('E002')).toBeInTheDocument();
  expect(within(items[0]).getByText('林美玲')).toBeInTheDocument();
  expect(within(items[0]).getByText('申請 #11')).toBeInTheDocument();
  expect(within(items[0]).getByRole('link', { name: '前往審核 E002 林美玲 申請 #11' })).toHaveAttribute(
    'href',
    '#staff?profile_request=11&return=web',
  );
  expect(within(items[1]).getByText('月嫂 #9')).toBeInTheDocument();
  expect(within(items[1]).getByRole('link', { name: '前往審核 月嫂 #9 申請 #12' })).toHaveAttribute(
    'href',
    '#staff?profile_request=12&return=web',
  );
});

it('groups review fields in scrollable comparison tables and highlights only changed values', async () => {
  get.mockResolvedValueOnce({ data: {
    id: 17, staff_id: 2, version: 1, status: 'pending',
    changes: {
      profile: {
        before: { city: '測試市', address: '測試地址甲' },
        after: { city: '測試市', address: '測試地址乙' },
      },
      bank: { before: null, after: { account_last4: '0002' } },
    },
  } });

  render(<StaffProfileChangeReview requestId={17} />);
  const tables = await screen.findAllByRole('table');
  expect(tables).toHaveLength(2);
  for (const table of tables) {
    expect(table).toHaveClass('staff-web-table');
    expect(table.parentElement).toHaveClass('staff-web-table-wrap');
    expect(table.closest('section')).toHaveClass('staff-web-review-section');
  }
  const addressRow = screen.getByRole('rowheader', { name: '詳細地址' }).closest('tr')!;
  const [oldAddress, newAddress] = within(addressRow).getAllByRole('cell');
  expect(oldAddress).not.toHaveClass('staff-web-review-changed');
  expect(newAddress).toHaveClass('staff-web-review-changed');
  expect(newAddress).toHaveTextContent('測試地址乙');
  const cityRow = screen.getByRole('rowheader', { name: '縣市' }).closest('tr')!;
  expect(within(cityRow).getAllByRole('cell')[1]).not.toHaveClass('staff-web-review-changed');
  expect(screen.getByText('0002')).toHaveClass('staff-web-review-changed');
});
