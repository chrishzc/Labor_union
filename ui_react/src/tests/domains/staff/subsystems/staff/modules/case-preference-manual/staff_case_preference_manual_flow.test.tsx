import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { UnsavedChangesProvider, useUnsavedNavigation } from '../../../../../../../components/UnsavedChanges';
import { StaffCasePreferenceManualEditor, StaffCasePreferenceManualPreview, updateManualDraftRow } from '../../../../../../../pages/StaffPage';
import { staffCasePreferenceManualClient } from '../../../../../../../api/staff_case_preferences/staff_case_preferences_client';
import { StaffCasePreferenceRelationsSchema } from '../../../../../../../api/staff_case_preferences/staff_case_preferences_schemas';
import type { StaffCasePreferenceRelations } from '../../../../../../../api/staff_case_preferences/staff_case_preferences_schemas';
import { STAFF_MANUAL_OPTIONS } from '../../integration/fixtures/staff_manual_options';

const relations: StaffCasePreferenceRelations = {
  service_regions: [{ value: '北區', detail: '原區域說明' }],
  rest_schedule: [{ value: '週休二日', detail: null }],
  service_periods: [{ value: '8小時(08:30-17:00)', detail: null, service_hours: 8, start_time: '08:30', end_time: '17:00', end_day_offset: 0 }],
  cooking_skills: [{ value: '其他', detail: '家常料理，保留原說明' }],
  holiday_availability: [{ value: '中秋節', detail: '需事先協調' }],
  baby_types: [{ value: '雙胞胎', detail: '原胎數說明' }],
};
const snapshot = { staff_id: 531, before: relations, after: relations, snapshot_fingerprint: 'a'.repeat(64), preview_fingerprint: null };
const preview = { ...snapshot, after: { ...relations, service_regions: [{ value: '東區', detail: null }] }, preview_fingerprint: 'b'.repeat(64) };

afterEach(() => vi.restoreAllMocks());
beforeEach(() => {
  vi.spyOn(staffCasePreferenceManualClient, 'query').mockResolvedValue(snapshot);
  vi.spyOn(staffCasePreferenceManualClient, 'queryOptions').mockResolvedValue(STAFF_MANUAL_OPTIONS);
  vi.spyOn(staffCasePreferenceManualClient, 'preview').mockResolvedValue(preview);
  vi.spyOn(staffCasePreferenceManualClient, 'apply').mockResolvedValue({ staff_id: 531, relations, snapshot_fingerprint: 'c'.repeat(64), preview_fingerprint: 'b'.repeat(64), idempotency_key: 'synthetic-preference', replayed: false });
});

describe('two informational service preferences and preserved imported facts', () => {
  it('offers only Hsinchu districts for new rows and preserves an existing retired region on save', async () => {
    const existing = { ...relations, service_regions: [{ value: '台北市', detail: '原匯入說明' }], rest_schedule: [{ value: '週一至週五', detail: '原排休說明' }] };
    vi.mocked(staffCasePreferenceManualClient.query).mockResolvedValue({ ...snapshot, before: existing, after: existing });
    render(<StaffCasePreferenceManualEditor staffId={531} directEditing />);
    const region = await screen.findByLabelText('可承接區域值1');
    expect(region).toHaveValue('台北市');
    expect(within(region).getByRole('option', { name: '既有值：台北市' })).toBeInTheDocument();
    const weekly = screen.getByLabelText('週間服務值1');
    expect(weekly).toHaveValue('週一至週五');
    expect(within(weekly).getByRole('option', { name: '既有值：週一至週五' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '新增週間服務條件' }));
    const weeklyAdded = screen.getByLabelText('週間服務值2');
    expect(Array.from(weeklyAdded.querySelectorAll('option')).map(option => option.value).filter(Boolean)).toEqual(['週休一日', '週休二日', '連續服務']);
    fireEvent.click(screen.getByRole('button', { name: '移除週間服務第2項' }));
    fireEvent.click(screen.getByRole('button', { name: '新增可承接區域條件' }));
    const added = screen.getByLabelText('可承接區域值2');
    expect(within(added).getAllByRole('option')).toHaveLength(17);
    for (const value of ['竹北市', '五峰鄉', '香山區']) expect(within(added).getByRole('option', { name: value })).toBeInTheDocument();
    for (const value of ['台北市', '新竹市', '新竹縣']) expect(within(added).queryByRole('option', { name: value })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '移除可承接區域第2項' }));
    fireEvent.click(screen.getByRole('button', { name: '儲存服務偏好' }));
    await waitFor(() => expect(staffCasePreferenceManualClient.apply).toHaveBeenCalledWith(531, expect.objectContaining(existing), expect.anything()));
    await screen.findByText('服務偏好已儲存。');
  });

  it('renders concrete before/after values and preserves source details', () => {
    render(<StaffCasePreferenceManualPreview preview={preview} />);
    expect(screen.getByText(/可承接區域（變更前）: 北區（原區域說明）/)).toBeInTheDocument();
    expect(screen.getByText(/可承接區域（變更後）: 東區/)).toBeInTheDocument();
    expect(screen.queryByText(/可承接時段/)).not.toBeInTheDocument();
  });

  it.each(['', '   ', '人工修正'])('previews before applying, preserves four imported relations and optional reason %j', async note => {
    render(<StaffCasePreferenceManualEditor staffId={531} directEditing />);
    fireEvent.change(await screen.findByLabelText('可承接區域值1'), { target: { value: '東區' } });
    fireEvent.change(screen.getByLabelText('接案條件備註（選填）'), { target: { value: note } });
    fireEvent.click(screen.getByRole('button', { name: '儲存服務偏好' }));
    await waitFor(() => expect(staffCasePreferenceManualClient.apply).toHaveBeenCalledWith(531, expect.objectContaining({
      ...relations, service_regions: [{ value: '東區', detail: null }], reason: note.trim(),
      expected_snapshot_fingerprint: snapshot.snapshot_fingerprint, preview_fingerprint: preview.preview_fingerprint,
    }), expect.objectContaining({ idempotencyKey: expect.stringContaining('staff-case-preference-'), signal: expect.any(AbortSignal) })));
    expect(vi.mocked(staffCasePreferenceManualClient.preview).mock.invocationCallOrder[0]).toBeLessThan(vi.mocked(staffCasePreferenceManualClient.apply).mock.invocationCallOrder[0]!);
    await screen.findByText('服務偏好已儲存。');
  });

  it('does not apply on preview failure and surfaces stale rejection without success', async () => {
    vi.mocked(staffCasePreferenceManualClient.preview).mockRejectedValueOnce(new Error('stale_snapshot'));
    render(<StaffCasePreferenceManualEditor staffId={531} directEditing />);
    await screen.findByLabelText('可承接區域值1');
    fireEvent.click(screen.getByRole('button', { name: '儲存服務偏好' }));
    await screen.findByText('stale_snapshot');
    expect(staffCasePreferenceManualClient.apply).not.toHaveBeenCalled();
    expect(screen.queryByText('服務偏好已儲存。')).not.toBeInTheDocument();
  });

  it('preserves unchanged details and comma-containing values while editing rows', () => {
    const next = updateManualDraftRow(relations, 'service_regions', 0, 'value', '東區');
    expect(next.service_regions[0]?.detail).toBe('原區域說明');
    expect(next.cooking_skills).toEqual(relations.cooking_skills);
    expect(StaffCasePreferenceRelationsSchema.parse(next).cooking_skills[0]?.detail).toBe('家常料理，保留原說明');
  });

  it('adds one pending choice, blocks incomplete save and cancels to the original two fields', async () => {
    render(<StaffCasePreferenceManualEditor staffId={531} directEditing />);
    await screen.findByLabelText('可承接區域值1');
    const preferences = within(screen.getByRole('region', { name: '服務偏好' }));
    expect(preferences.getAllByRole('group')).toHaveLength(2);
    expect(preferences.getAllByRole('combobox')).toHaveLength(2);
    fireEvent.click(preferences.getByRole('button', { name: '新增可承接區域條件' }));
    expect(preferences.getByRole('button', { name: '新增可承接區域條件' })).toBeDisabled();
    expect(screen.getByLabelText('可承接區域值2').querySelector('option[value="北區"]')).toBeDisabled();
    fireEvent.click(preferences.getByRole('button', { name: '儲存服務偏好' }));
    expect(screen.getByText('請選擇新增條件，或移除尚未選擇的項目。')).toBeInTheDocument();
    expect(staffCasePreferenceManualClient.preview).not.toHaveBeenCalled();
    fireEvent.click(preferences.getByRole('button', { name: '取消變更' }));
    expect(preferences.getAllByRole('combobox')).toHaveLength(2);
    expect(screen.getByLabelText('可承接區域值1')).toHaveValue('北區');
  });

  it('shows all four imported topics read-only under professional data, outside preferences', async () => {
    render(<StaffCasePreferenceManualEditor staffId={531} directEditing />);
    await screen.findByLabelText('可承接區域值1');
    const information = within(screen.getByRole('region', { name: '專業資格與服務資料' }));
    for (const value of ['8小時(08:30-17:00)', '其他（家常料理，保留原說明）', '中秋節（需事先協調）', '雙胞胎（原胎數說明）']) expect(information.getByText(value)).toBeInTheDocument();
    expect(information.queryAllByRole('combobox')).toHaveLength(0);
    expect(screen.queryByLabelText('可承接時段開始時間1')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('下廚能力值1')).not.toBeInTheDocument();
  });

  it('keeps preferences unavailable on option failure and allows reload', async () => {
    vi.mocked(staffCasePreferenceManualClient.queryOptions).mockRejectedValueOnce(new Error('選項暫時無法載入'));
    render(<StaffCasePreferenceManualEditor staffId={531} directEditing />);
    await screen.findByText('選項暫時無法載入');
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新查詢' }));
    await screen.findByLabelText('可承接區域值1');
  });

  it('只修改單一偏好後直接離開時，離開防護只顯示被修改的偏好欄位與正確前後值', async () => {
    function PreferenceLeaveHost() {
      const { requestLeave } = useUnsavedNavigation();
      return <>
        <StaffCasePreferenceManualEditor staffId={531} directEditing />
        <button type="button" onClick={() => requestLeave(vi.fn())}>離開月嫂抽屜</button>
      </>;
    }
    render(<UnsavedChangesProvider><PreferenceLeaveHost /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('可承接區域值1'), { target: { value: '東區' } });
    fireEvent.click(screen.getByRole('button', { name: '離開月嫂抽屜' }));

    const dialog = within(screen.getByRole('dialog', { name: '尚有未儲存的變更' }));
    expect(dialog.getByRole('rowheader', { name: '可承接區域' })).toBeInTheDocument();
    expect(dialog.getByRole('cell', { name: '北區（原區域說明）' })).toBeInTheDocument();
    expect(dialog.getByRole('cell', { name: '東區' })).toBeInTheDocument();
    expect(dialog.queryByRole('rowheader', { name: '接案能力' })).not.toBeInTheDocument();
    expect(dialog.queryByRole('rowheader', { name: '週間服務' })).not.toBeInTheDocument();
    expect(dialog.queryByText(/8小時|家常料理|中秋節|雙胞胎/)).not.toBeInTheDocument();
  });
});

describe('preference mutation intent recovery', () => {
  it('coalesces synchronous saves and ignores a late apply receipt after changing staff', async () => {
    let resolve!: (value: Awaited<ReturnType<typeof staffCasePreferenceManualClient.apply>>) => void;
    vi.mocked(staffCasePreferenceManualClient.apply).mockReturnValueOnce(new Promise(r=>{resolve=r;}));
    const onUpdated=vi.fn();
    const {rerender}=render(<StaffCasePreferenceManualEditor staffId={531} directEditing onUpdated={onUpdated}/>);
    await screen.findByLabelText('可承接區域值1');
    const save=screen.getByRole('button',{name:'儲存服務偏好'});
    await act(async()=>{
      save.dispatchEvent(new MouseEvent('click',{bubbles:true}));
      save.dispatchEvent(new MouseEvent('click',{bubbles:true}));
    });
    expect(staffCasePreferenceManualClient.preview).toHaveBeenCalledOnce();
    expect(staffCasePreferenceManualClient.apply).toHaveBeenCalledOnce();
    vi.mocked(staffCasePreferenceManualClient.query).mockResolvedValue({...snapshot,staff_id:532});
    rerender(<StaffCasePreferenceManualEditor staffId={532} directEditing onUpdated={onUpdated}/>);
    await screen.findByLabelText('可承接區域值1');
    fireEvent.change(screen.getByLabelText('接案條件備註（選填）'),{target:{value:'new staff'}});
    await act(async()=>resolve({staff_id:531,relations,snapshot_fingerprint:'c'.repeat(64),preview_fingerprint:'b'.repeat(64),idempotency_key:'synthetic',replayed:false}));
    expect(onUpdated).not.toHaveBeenCalled();
    expect(screen.getByLabelText('接案條件備註（選填）')).toHaveValue('new staff');
    expect(screen.getByRole('button',{name:'儲存服務偏好'})).toBeEnabled();
  });
  it.each([
    new Error('unknown outcome'),
    new ApiHttpError(409, 'retryable_conflict', 'unknown outcome', true),
    new ApiHttpError(422, 'retryable_validation', 'unknown outcome', true),
    new ApiHttpError(408, 'timeout', 'unknown outcome'),
    new ApiHttpError(429, 'rate_limit', 'unknown outcome'),
    new ApiHttpError(429, 'rate_limit', 'unknown outcome', true),
  ])('retries an unknown result with the exact prior mutation key and payload (%j)', async error => {
    vi.mocked(staffCasePreferenceManualClient.apply).mockRejectedValueOnce(error);
    render(<StaffCasePreferenceManualEditor staffId={531} directEditing />);
    fireEvent.change(await screen.findByLabelText('可承接區域值1'),{target:{value:'東區'}});
    fireEvent.click(screen.getByRole('button',{name:'儲存服務偏好'}));
    await screen.findByText('unknown outcome');
    fireEvent.click(screen.getByRole('button',{name:'儲存服務偏好'}));
    await screen.findByText('服務偏好已儲存。');
    const calls = vi.mocked(staffCasePreferenceManualClient.apply).mock.calls;
    expect(calls).toHaveLength(2);
    expect(calls[1][1]).toEqual(calls[0][1]);
    expect(calls[1][2].idempotencyKey).toBe(calls[0][2].idempotencyKey);
  });
  it.each(['draft','draft reverted','reason reverted','4xx','409'])('allocates a new key after %s is changed or rejected', async kind => {
    vi.mocked(staffCasePreferenceManualClient.apply).mockRejectedValueOnce(kind==='4xx' ? new ApiHttpError(422,'invalid','failure') : kind==='409' ? new ApiHttpError(409,'conflict','failure') : new Error('failure'));
    render(<StaffCasePreferenceManualEditor staffId={531} directEditing />);
    await screen.findByLabelText('可承接區域值1');
    fireEvent.click(screen.getByRole('button',{name:'儲存服務偏好'}));
    await screen.findByText('failure');
    if(kind==='draft' || kind==='reason reverted') {
      const reason=screen.getByLabelText('接案條件備註（選填）');
      fireEvent.change(reason,{target:{value:'new intent'}});
      if(kind==='reason reverted') fireEvent.change(reason,{target:{value:''}});
    }
    if(kind==='draft reverted') {
      const rest=screen.getByLabelText('週間服務值1');
      fireEvent.change(rest,{target:{value:'週休一日'}});
      fireEvent.change(rest,{target:{value:'週休二日'}});
    }
    fireEvent.click(screen.getByRole('button',{name:'儲存服務偏好'}));
    await screen.findByText('服務偏好已儲存。');
    const calls=vi.mocked(staffCasePreferenceManualClient.apply).mock.calls;
    expect(calls[1][2].idempotencyKey).not.toBe(calls[0][2].idempotencyKey);
  });
});
