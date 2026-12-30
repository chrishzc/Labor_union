import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { StaffApplicationsReview } from '../components/StaffApplicationsReview';
import { staffApplicationsClient, type StaffApplicationDetail } from '../api/staff/staff_applications_client';
import { ApiHttpError } from '../api/shared/typed_errors';

const summary = {
  id: '1042', status: 'pending', version: 1, name: '測試月嫂', bank_account_masked: '••••3456',
  submitted_at: '2026-12-03T02:30:00Z',
} as const;
const detail: StaffApplicationDetail = {
  ...summary, suggested_union_no: 'T010', reason: null, approved_union_no: null,
  application: {
    profile: {
      name: summary.name, identity_card: 'TEST00123', birthday: '1985-05-15', phone: '0900000000', tel: null,
      tel_ext: null, email: 'example@example.test', city: '新竹市', zip_code: null, address: '測試地址', education: null,
      emergency_contact_name: null, emergency_contact_phone: null,
    },
    bank: { bank_code: '999', branch_code: '0001', account_no: '00000123456', account_holder: '測試戶名' },
    preferences: {
      service_regions: ['北區'], service_hours: [4], preferred_start_times: ['08:00'], min_days: null, max_days: null,
      rest_schedule: ['週休二日'], baby_types: ['單胞胎'], holiday_availability: ['農曆春節'],
      transportation: [], notes: null,
    },
  },
};

function setup() {
  vi.spyOn(staffApplicationsClient, 'list').mockImplementation(async filter => (
    filter === 'pending' ? { items: [summary], pending_count: 1 } : { items: [], pending_count: 0 }
  ));
  const query = vi.spyOn(staffApplicationsClient, 'detail').mockResolvedValue(detail);
  const availability = vi.spyOn(staffApplicationsClient, 'unionNumberAvailability').mockImplementation(async unionNo => ({
    union_no: unionNo, available: unionNo !== 'T001',
  }));
  const onPendingCount = vi.fn();
  const onApproved = vi.fn();
  render(<StaffApplicationsReview initialId="1042" onPendingCount={onPendingCount} onApproved={onApproved} />);
  return { query, availability, onPendingCount, onApproved };
}

describe('new caregiver application review', () => {
  afterEach(() => vi.restoreAllMocks());

  it('renders application details and the decision together without duplicate keys', async () => {
    const error = vi.spyOn(console, 'error');
    try {
      setup();
      expect(await screen.findByText(/戶名與申請人姓名不同/)).toBeVisible();
      expect(screen.getByRole('button', { name: '核准申請' })).toBeVisible();
      expect(error.mock.calls.filter(([message]) => /same key|unique.*key.*prop/i.test(String(message)))).toEqual([]);
    } finally {
      error.mockRestore();
    }
  });

  it('uses the notification ID, masks by default, and checks a duplicate number before approval', async () => {
    const { query, onPendingCount, availability } = setup();
    expect(await screen.findByRole('heading', { name: '申請 #1042' })).toBeInTheDocument();
    expect(query).toHaveBeenCalledWith('1042', expect.any(AbortSignal));
    await waitFor(() => expect(onPendingCount).toHaveBeenCalledWith(1));
    expect(screen.getByText(/戶名與申請人姓名不同/)).toBeInTheDocument();
    expect(screen.queryByText('00000123456')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '顯示完整帳號' }));
    expect(screen.getByText('00000123456')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '隱藏完整帳號' }));
    expect(screen.queryByText('00000123456')).not.toBeInTheDocument();
    const unionNo = screen.getByLabelText('工會編號');
    expect(unionNo).toHaveValue('T010');
    fireEvent.change(unionNo, { target: { value: 'T001' } });
    expect(await screen.findByRole('alert')).toHaveTextContent('此工會編號已使用');
    expect(screen.getByRole('alert')).toHaveClass('ui-feedback-banner--error');
    expect(availability).toHaveBeenCalledWith('T001', expect.any(AbortSignal));
    expect(screen.getByRole('button', { name: '核准申請' })).toBeDisabled();
  });

  it('confirms the decision once and refreshes the roster and processed view after approval', async () => {
    const { query, onApproved, onPendingCount } = setup();
    const decide = vi.spyOn(staffApplicationsClient, 'decide').mockResolvedValue({ id: '1042', status: 'approved', version: 2 });
    fireEvent.click(await screen.findByRole('button', { name: '核准申請' }));
    expect(decide).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog', { name: '確認核准申請' });
    query.mockResolvedValue({ ...detail, status: 'approved', version: 2, approved_union_no: 'T010', application: null });
    fireEvent.click(within(dialog).getByRole('button', { name: '確認送出' }));
    expect(await screen.findByText('核准工會編號：T010')).toBeInTheDocument();
    expect(screen.getByText('已核准申請並完成月嫂建檔。')).toHaveClass('ui-feedback-banner--success');
    expect(decide).toHaveBeenCalledTimes(1);
    expect(decide).toHaveBeenCalledWith('1042', { type: 'approve', expected_version: 1, union_no: 'T010' });
    expect(onApproved).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: '已處理' })).toHaveAttribute('aria-pressed', 'true');
    await waitFor(() => expect(onPendingCount).toHaveBeenCalledWith(0));
    expect(screen.queryByText('00000123456')).not.toBeInTheDocument();
  });

  it('reads the winning decision after a 409 and never repeats the stale mutation', async () => {
    const { query, onApproved } = setup();
    const decide = vi.spyOn(staffApplicationsClient, 'decide').mockRejectedValue(
      new ApiHttpError(409, 'staff_application_version_conflict', '申請已由其他承辦處理。'),
    );
    await screen.findByRole('heading', { name: '申請 #1042' });
    fireEvent.change(screen.getByLabelText('拒絕原因'), { target: { value: '申請人已撤回' } });
    fireEvent.click(screen.getByRole('button', { name: '拒絕申請' }));
    query.mockResolvedValue({ ...detail, status: 'rejected', version: 2, reason: '已撤回', application: null });
    fireEvent.click(within(screen.getByRole('dialog', { name: '確認拒絕申請' }))
      .getByRole('button', { name: '確認送出' }));
    expect(await screen.findByText('拒絕原因：已撤回')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('申請已由其他承辦處理');
    expect(screen.getByRole('alert')).toHaveClass('ui-feedback-banner--error');
    expect(decide).toHaveBeenCalledTimes(1);
    expect(decide).toHaveBeenCalledWith('1042', { type: 'reject', expected_version: 1, reason: '申請人已撤回' });
    expect(screen.queryByRole('button', { name: '核准申請' })).not.toBeInTheDocument();
    expect(onApproved).not.toHaveBeenCalled();
  });

  it('requires explicit recovery of an uncertain approval with the same number', async () => {
    const { query, availability } = setup();
    const decide = vi.spyOn(staffApplicationsClient, 'decide').mockRejectedValueOnce(
      new ApiHttpError(503, 'staff_application_approval_unavailable', '核准結果尚待核對。', true),
    ).mockResolvedValueOnce({ id: '1042', status: 'approved', version: 3 });
    fireEvent.click(await screen.findByRole('button', { name: '核准申請' }));
    query.mockResolvedValue({ ...detail, status: 'approving', version: 2 });
    fireEvent.click(within(screen.getByRole('dialog', { name: '確認核准申請' }))
      .getByRole('button', { name: '確認送出' }));
    const retry = await screen.findByRole('button', { name: '核對並續辦原核准' });
    expect(screen.getByText(/前次核准尚待確認/)).toHaveClass('ui-feedback-banner--warning');
    expect(screen.getByRole('alert')).toHaveClass('ui-feedback-banner--warning');
    expect(decide).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('原核准工會編號')).toHaveValue('T010');
    expect(screen.queryByRole('button', { name: '拒絕申請' })).not.toBeInTheDocument();
    // A persisted number may already exist; the owner's idempotent approval checks recovery.
    availability.mockResolvedValue({ union_no: 'T010', available: false });
    fireEvent.click(retry);
    query.mockResolvedValue({ ...detail, status: 'approved', version: 3, approved_union_no: 'T010', application: null });
    fireEvent.click(within(screen.getByRole('dialog', { name: '確認核准申請' }))
      .getByRole('button', { name: '確認送出' }));
    expect(await screen.findByText('核准工會編號：T010')).toBeInTheDocument();
    expect(decide).toHaveBeenCalledTimes(2);
    expect(decide).toHaveBeenNthCalledWith(2, '1042', { type: 'approve', expected_version: 2, union_no: 'T010' });
  });
});
