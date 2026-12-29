/** Current Staff six-relation preference integration through the #staff page. */
import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiHttpError } from '../api/shared/typed_errors';
import { staffCasePreferenceManualClient } from '../api/staff_case_preferences/staff_case_preferences_client';
import type { StaffCasePreferenceManualSnapshot, StaffCasePreferenceRelations } from '../api/staff_case_preferences/staff_case_preferences_schemas';
import { staffDirectoryClient } from '../api/staff_directory/staff_directory_client';
import { StaffPage } from '../pages/StaffPage';
import { staffProfileClient } from '../api/staff_profile/staff_profile_client';
import { staffQualificationMasterClient } from '../api/staff/qualification_master_client';
import { STAFF_PROFILE } from './domains/staff/subsystems/staff/modules/staff-roster-profile/fixtures/staff_profile_contract_fixtures';
import { STAFF_QUALIFICATION_MASTER } from './fixtures/staff/staff_qualification_contract_fixtures';
import { STAFF_PAGE_ONE } from './fixtures/staff/staff_directory_contract_fixtures';
import { STAFF_MANUAL_OPTIONS } from './domains/staff/subsystems/staff/integration/fixtures/staff_manual_options';

const RELATIONS: StaffCasePreferenceRelations = {
  service_regions: [{ value: '北區', detail: '既有說明' }],
  service_periods: [{ value: '白天', detail: null }],
  cooking_skills: [{ value: '家常菜', detail: null }],
  holiday_availability: [{ value: '需確認', detail: null }],
  rest_schedule: [{ value: '週休二日', detail: null }],
  baby_types: [{ value: '單胞胎', detail: null }],
};
const SNAPSHOT: StaffCasePreferenceManualSnapshot = {
  staff_id: 11, before: RELATIONS, after: RELATIONS,
  snapshot_fingerprint: 'a'.repeat(64), preview_fingerprint: null,
};
const PREVIEW: StaffCasePreferenceManualSnapshot = {
  ...SNAPSHOT,
  after: { ...RELATIONS, service_regions: [{ value: '東區', detail: null }] },
  preview_fingerprint: 'b'.repeat(64),
};

async function openPreferences(): Promise<void> {
  render(<StaffPage />);
  await screen.findByText('去敏人員甲');
  fireEvent.click(screen.getByRole('button', { name: '查看 去敏人員甲 的詳情' }));
  await screen.findByRole('combobox', { name: '可承接區域值1' });
}

const preferenceEditor = () => within(document.querySelector('[data-surface-id="staff.qualification.case-preference-manual"]') as HTMLElement);

describe('Staff current six-relation preference flow', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(staffDirectoryClient, 'queryPage').mockResolvedValue({ ...STAFF_PAGE_ONE, next_cursor: null });
    vi.spyOn(staffProfileClient, 'query').mockResolvedValue(STAFF_PROFILE);
    vi.spyOn(staffQualificationMasterClient, 'query').mockResolvedValue(STAFF_QUALIFICATION_MASTER);
    vi.spyOn(staffDirectoryClient, 'resetPagination').mockImplementation(() => undefined);
    vi.spyOn(staffCasePreferenceManualClient, 'query').mockResolvedValue(SNAPSHOT);
    vi.spyOn(staffCasePreferenceManualClient, 'queryOptions').mockResolvedValue(STAFF_MANUAL_OPTIONS);
    vi.spyOn(staffCasePreferenceManualClient, 'preview').mockImplementation(async (_staffId, relations) => ({ ...PREVIEW, after: relations }));
    vi.spyOn(staffCasePreferenceManualClient, 'apply').mockResolvedValue({
      staff_id: 11, relations: PREVIEW.after, snapshot_fingerprint: 'c'.repeat(64),
      preview_fingerprint: 'b'.repeat(64), idempotency_key: 'staff-current-preference', replayed: false,
    });
  });
  afterEach(() => vi.restoreAllMocks());

  it('offers a direct retry after the owner Query fails', async () => {
    vi.mocked(staffCasePreferenceManualClient.query)
      .mockRejectedValueOnce(new Error('六項偏好暫時失敗'))
      .mockResolvedValueOnce(SNAPSHOT);
    render(<StaffPage />);
    await screen.findByText('去敏人員甲');
    fireEvent.click(screen.getByRole('button', { name: '查看 去敏人員甲 的詳情' }));
    expect(await screen.findByText('六項偏好暫時失敗')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新查詢' }));
    expect(await screen.findByRole('combobox', { name: '可承接區域值1' })).toBeEnabled();
    expect(staffCasePreferenceManualClient.query).toHaveBeenCalledTimes(2);
  });

  it('runs Query, Preview, confirmed Apply, and owner readback once each', async () => {
    const saved = { ...PREVIEW, before: PREVIEW.after, snapshot_fingerprint: 'c'.repeat(64), preview_fingerprint: null };
    vi.mocked(staffCasePreferenceManualClient.query).mockResolvedValueOnce(SNAPSHOT).mockResolvedValueOnce(saved);
    await openPreferences();
    fireEvent.change(screen.getByLabelText('可承接區域值1'), { target: { value: '東區' } });
    expect(screen.getByLabelText('接案條件備註（選填）')).toHaveValue('');
    fireEvent.click(preferenceEditor().getByRole('button', { name: '儲存服務偏好' }));
    expect(preferenceEditor().queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await screen.findByText('服務偏好已儲存。');
    expect(staffCasePreferenceManualClient.preview).toHaveBeenCalledTimes(1);
    expect(staffCasePreferenceManualClient.apply).toHaveBeenCalledWith(
      11,
      expect.objectContaining({ service_regions: [{ value: '東區', detail: null }], expected_snapshot_fingerprint: 'a'.repeat(64), preview_fingerprint: 'b'.repeat(64), reason: '' }),
      expect.objectContaining({ idempotencyKey: expect.any(String), signal: expect.any(AbortSignal) }),
    );
    expect(staffCasePreferenceManualClient.query).toHaveBeenCalledTimes(2);
  });

  it('editing relations before Save checks and applies only the latest intent', async () => {
    await openPreferences();
    fireEvent.change(screen.getByLabelText('接案條件備註（選填）'), { target: { value: '測試失效' } });
    fireEvent.change(screen.getByLabelText('可承接區域值1'), { target: { value: '東區' } });
    fireEvent.change(screen.getByLabelText('可承接區域值1'), { target: { value: '竹北市' } });
    expect(preferenceEditor().queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('staff-case-preference-manual-preview')).not.toBeInTheDocument();
    expect(staffCasePreferenceManualClient.apply).not.toHaveBeenCalled();
    expect(staffCasePreferenceManualClient.preview).not.toHaveBeenCalled();
    const latest = { ...RELATIONS, service_regions: [{ value: '竹北市', detail: null }] };
    vi.mocked(staffCasePreferenceManualClient.query).mockResolvedValue({
      ...SNAPSHOT, before: latest, after: latest, snapshot_fingerprint: 'c'.repeat(64),
    });
    vi.mocked(staffCasePreferenceManualClient.apply).mockResolvedValue({
      staff_id: 11, relations: latest, snapshot_fingerprint: 'c'.repeat(64),
      preview_fingerprint: 'b'.repeat(64), idempotency_key: 'staff-current-preference', replayed: false,
    });
    fireEvent.click(preferenceEditor().getByRole('button', { name: '儲存服務偏好' }));
    await screen.findByText('服務偏好已儲存。');
    expect(staffCasePreferenceManualClient.preview).toHaveBeenCalledExactlyOnceWith(
      11, expect.objectContaining({ service_regions: [{ value: '竹北市', detail: null }] }), expect.any(Object),
    );
    expect(staffCasePreferenceManualClient.apply).toHaveBeenCalledExactlyOnceWith(
      11, expect.objectContaining({ service_regions: [{ value: '竹北市', detail: null }],
        expected_snapshot_fingerprint: 'a'.repeat(64), preview_fingerprint: 'b'.repeat(64), reason: '測試失效' }),
      expect.objectContaining({ idempotencyKey: expect.any(String) }),
    );
  });

  it.each([false, true])('asks in-line before discarding a draft when preferences really changed (discard=%s)', async discard => {
    vi.mocked(staffCasePreferenceManualClient.apply).mockRejectedValueOnce(new ApiHttpError(409, 'staff_case_preference_stale_snapshot', 'stale_snapshot'));
    const changed = { ...SNAPSHOT, after: { ...SNAPSHOT.after, service_regions: [{ value: '東區', detail: null }] }, snapshot_fingerprint: 'd'.repeat(64) };
    vi.mocked(staffCasePreferenceManualClient.query).mockResolvedValueOnce(SNAPSHOT).mockResolvedValueOnce(changed)
      .mockResolvedValue(discard ? changed : { ...SNAPSHOT, snapshot_fingerprint: 'e'.repeat(64) });
    await openPreferences();
    fireEvent.change(screen.getByLabelText('接案條件備註（選填）'), { target: { value: '原草稿備註' } });
    fireEvent.click(preferenceEditor().getByRole('button', { name: '儲存服務偏好' }));
    await screen.findByText('stale_snapshot');
    fireEvent.click(screen.getByRole('button', { name: '重新查詢' }));
    expect(await screen.findByText('最新服務偏好已變更，重新載入會清除未儲存輸入。')).toBeVisible();
    expect(screen.queryByRole('button', { name: '儲存服務偏好' })).not.toBeInTheDocument();
    if (discard) {
      fireEvent.click(await screen.findByRole('button', { name: '放棄變更並重新載入' }));
    } else {
      fireEvent.click(await screen.findByRole('button', { name: '保留原輸入' }));
      expect(screen.getByText(/已取消重新載入，原輸入仍保留/)).toBeVisible();
      fireEvent.click(screen.getByRole('button', { name: '重新查詢' }));
    }
    expect(await screen.findByRole('combobox', { name: '可承接區域值1' })).toBeEnabled();
    expect(screen.getByLabelText('接案條件備註（選填）')).toHaveValue(discard ? '' : '原草稿備註');
    expect(staffCasePreferenceManualClient.query).toHaveBeenCalledTimes(3);
    expect(staffCasePreferenceManualClient.apply).toHaveBeenCalledOnce();
  });

  it('fails closed on stale Apply and requires a fresh Query', async () => {
    vi.mocked(staffCasePreferenceManualClient.apply).mockRejectedValueOnce(new ApiHttpError(409, 'staff_case_preference_stale_snapshot', 'stale_snapshot'));
    await openPreferences();
    fireEvent.change(screen.getByLabelText('接案條件備註（選填）'), { target: { value: '測試 stale' } });
    fireEvent.click(preferenceEditor().getByRole('button', { name: '儲存服務偏好' }));
    expect(preferenceEditor().queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    expect(await screen.findByText('stale_snapshot')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重新查詢' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '儲存服務偏好' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新查詢' }));
    expect(await screen.findByRole('combobox', { name: '可承接區域值1' })).toBeEnabled();
    expect(staffCasePreferenceManualClient.query).toHaveBeenCalledTimes(2);
    expect(screen.getByLabelText('接案條件備註（選填）')).toHaveValue('測試 stale');
    expect(screen.queryByText('服務偏好已儲存。')).not.toBeInTheDocument();
  });
});
