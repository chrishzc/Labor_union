import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiNetworkError } from '../../../../../../../api/shared/typed_errors';
import { MatchingPlanSyncNotice } from '../../../../../../../components/MatchingPlanSyncNotice';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';
import { ordersMutationClient } from '../../../../../../../api/orders/order_mutation_client';
import { orderTermsMutationClient, type OrderTermsQuery } from '../../../../../../../api/orders/order_terms_mutation_client';
import { MatchingPlanSyncSchema, type MatchingPlanSync } from '../../../../../../../api/orders/matching_plan_sync_schemas';
import type { ServiceDateConfirmationQueryView, ServiceDateConfirmationPreviewView } from '../../../../../../../api/orders/order_mutation_schemas';

const CASE = 'ANONYMOUS-DATE-COMPARE';
const retained = ['2027-02-04', '2027-02-08'];
const suggested = ['2027-02-04', '2027-02-05'];
const sync: MatchingPlanSync = {
  status: 'manual_required', reason: '原確認日期需要重新確認', expected_service_dates: suggested,
  matching_service_dates: retained, can_align: false, requires_date_reconfirmation: true,
  plan_id: 1, plan_version: 2, matching_segment_id: 3,
};
const query: ServiceDateConfirmationQueryView = {
  case_no: CASE, order_version: 5, scheduling_version: 4, current_version: 2,
  current_dates: retained, suggested_dates: retained, selectable_dates: [...new Set([...retained, ...suggested])],
  contracted_service_days: 2, bound_staff: [], arrangement_pending: false,
};
const terms = (matching_plan_sync: MatchingPlanSync, order_version = 5) =>
  ({ case_no: CASE, order_version, scheduling_version: order_version === 5 ? 4 : 5, matching_plan_sync }) as OrderTermsQuery;
const preview = (dates: string[]): ServiceDateConfirmationPreviewView => ({
  case_no: CASE, order_version: 5, scheduling_version: 4, current_version: 2,
  service_dates: dates, weeks: [], preview_fingerprint: 'a'.repeat(64),
});
const synced = { ...sync, status: 'synced' as const, plan_version: 3, matching_segment_id: 4, requires_date_reconfirmation: false };
function mount(input = sync) {
  const open = vi.fn(), refreshed = vi.fn();
  const view = render(<MatchingPlanSyncNotice caseNo={CASE} orderVersion={5} sync={input}
    onOpenMatching={vi.fn()} onOpenServiceDates={open} onRefreshed={refreshed} />);
  return { ...view, open, refreshed };
}
beforeEach(() => {
  orderMutationFlowStore.clearAll();
  vi.spyOn(ordersMutationClient, 'getServiceDates').mockResolvedValue(query);
  vi.spyOn(orderTermsMutationClient, 'query').mockResolvedValue(terms(sync));
  vi.spyOn(ordersMutationClient, 'previewServiceDates').mockImplementation(async (_case, payload)=>preview(payload.service_dates));
  vi.spyOn(ordersMutationClient, 'applyServiceDates').mockResolvedValue({
    case_no: CASE, order_version: 6, scheduling_version: 5, confirmed_version: 3,
    service_dates: suggested, preview_fingerprint: 'a'.repeat(64), matching_plan_sync: synced,
  });
});
afterEach(() => vi.restoreAllMocks());

describe('service date version comparison', () => {
  it('compares saved dates instead of GET suggestions or matching bounds; navigates calendar without a write', async () => {
    const { open } = mount();
    expect(await screen.findByText('目前保留版本（舊確認版）')).toBeInTheDocument();
    expect(screen.getByText('依最新條件重算（新建議版）')).toBeInTheDocument();
    expect(screen.getByText('2027-02-04 ～ 2027-02-08｜共 2 天')).toBeInTheDocument();
    expect(screen.getByText('新增上班：').parentElement).toHaveTextContent('2027-02-05');
    expect(screen.getByText('新增休假：').parentElement).toHaveTextContent('2027-02-08');
    fireEvent.click(screen.getByRole('button', {name:'自訂日期確認'}));
    expect(open).toHaveBeenCalledOnce();
    expect(ordersMutationClient.applyServiceDates).not.toHaveBeenCalled();
  });
  it('does not render comparison for identical date arrays', async () => {
    vi.mocked(ordersMutationClient.getServiceDates).mockResolvedValue({...query, current_dates: suggested});
    mount();
    await waitFor(()=>expect(ordersMutationClient.getServiceDates).toHaveBeenCalled());
    expect(screen.queryByText('目前保留版本（舊確認版）')).not.toBeInTheDocument();
  });
  it('requires actual date reconfirmation flag for write actions even when dates differ', async () => {
    mount({...sync, requires_date_reconfirmation: false});
    expect(await screen.findByText('目前保留版本（舊確認版）')).toBeInTheDocument();
    expect(screen.queryByRole('button',{name:'套用新版本並同步媒合方案'})).not.toBeInTheDocument();
  });
  it('previews, applies and observes selection before refreshing exact matching plan', async () => {
    vi.mocked(ordersMutationClient.getServiceDates).mockResolvedValueOnce(query).mockResolvedValueOnce(query)
      .mockResolvedValue({...query, order_version:6, scheduling_version:5, current_version:3,current_dates:suggested});
    vi.mocked(orderTermsMutationClient.query).mockResolvedValueOnce(terms(sync)).mockResolvedValue(terms({...synced,status:'unchanged'},6));
    const { refreshed } = mount();
    fireEvent.click(await screen.findByRole('button',{name:'套用新版本並同步媒合方案'}));
    await waitFor(()=>expect(refreshed).toHaveBeenCalledWith(expect.objectContaining({order_version:6}), synced));
    expect(ordersMutationClient.previewServiceDates).toHaveBeenCalledWith(CASE, {service_dates:suggested}, undefined);
    expect(ordersMutationClient.applyServiceDates).toHaveBeenCalledOnce();
    expect(orderMutationFlowStore.getServiceDatesDraft(CASE)?.status).toBe('observed');
  });
  it('candidate: keeps the same service day array when explicitly reconfirming the retained version', async () => {
    vi.mocked(ordersMutationClient.getServiceDates).mockResolvedValueOnce(query).mockResolvedValueOnce(query)
      .mockResolvedValue({...query, order_version:6, scheduling_version:5, current_version:3,current_dates:retained});
    vi.mocked(orderTermsMutationClient.query).mockResolvedValueOnce(terms(sync)).mockResolvedValue(terms({...synced,status:'unchanged',expected_service_dates:retained},6));
    vi.mocked(ordersMutationClient.applyServiceDates).mockResolvedValue({
      case_no: CASE, order_version:6, scheduling_version:5, confirmed_version:3, service_dates:retained,
      preview_fingerprint:'a'.repeat(64),matching_plan_sync:{...synced,expected_service_dates:retained},
    });
    const { refreshed } = mount();
    fireEvent.click(await screen.findByRole('button',{name:'沿用目前確認版（不更新）'}));
    await waitFor(()=>expect(refreshed).toHaveBeenCalledTimes(1));
    expect(ordersMutationClient.applyServiceDates).toHaveBeenCalledWith(CASE,
      expect.objectContaining({service_dates:retained}),expect.anything());
  });
  it('displays the finance-freeze reminder even when matching dates remain aligned', () => {
    mount({...synced, status:'unchanged', accounting_freeze_reminder:'帳務已凍結，未自動更新到期日。'});
    expect(screen.getByText('帳務已凍結，未自動更新到期日。')).toBeInTheDocument();
    expect(screen.queryByText('目前保留版本（舊確認版）')).not.toBeInTheDocument();
    expect(ordersMutationClient.applyServiceDates).not.toHaveBeenCalled();
  });
  it('retains a finance freeze result when the latest matching query is unchanged', async () => {
    const reminder = '帳務已凍結，未自動更新到期日。';
    vi.mocked(ordersMutationClient.applyServiceDates).mockResolvedValueOnce({
      case_no:CASE, order_version:6, scheduling_version:5, confirmed_version:3,
      service_dates:suggested, preview_fingerprint:'a'.repeat(64), matching_plan_sync:synced,
      accounting_freeze_reminder:reminder,
    });
    vi.mocked(ordersMutationClient.getServiceDates).mockResolvedValueOnce(query).mockResolvedValueOnce(query)
      .mockResolvedValue({...query, order_version:6, scheduling_version:5, current_version:3,current_dates:suggested});
    vi.mocked(orderTermsMutationClient.query).mockResolvedValueOnce(terms(sync))
      .mockResolvedValue(terms({...synced,status:'unchanged'},6));
    const { refreshed } = mount();
    fireEvent.click(await screen.findByRole('button',{name:'套用新版本並同步媒合方案'}));
    await waitFor(()=>expect(refreshed).toHaveBeenCalledWith(expect.anything(),expect.objectContaining({accounting_freeze_reminder:reminder})));
    expect(ordersMutationClient.applyServiceDates).toHaveBeenCalledTimes(1);
  });
  it('never applies a stale preview', async () => {
    vi.mocked(ordersMutationClient.previewServiceDates).mockResolvedValue({...preview(suggested),current_version:3});
    mount();
    fireEvent.click(await screen.findByRole('button',{name:'套用新版本並同步媒合方案'}));
    expect(await screen.findByText(/日期預覽版本不符/)).toBeInTheDocument();
    expect(ordersMutationClient.applyServiceDates).not.toHaveBeenCalled();
  });
  it('does not start a new apply while the result of the original apply is unknown', async () => {
    vi.mocked(ordersMutationClient.applyServiceDates).mockRejectedValueOnce(new ApiNetworkError('網路中斷'));
    const { open } = mount();
    fireEvent.click(await screen.findByRole('button',{name:'套用新版本並同步媒合方案'}));
    await waitFor(()=>expect(orderMutationFlowStore.getServiceDatesDraft(CASE)?.status).toBe('outcome_unknown'));
    const key = orderMutationFlowStore.getServiceDatesDraft(CASE)?.idempotencyKey;
    expect(screen.getByRole('button',{name:'套用新版本並同步媒合方案'})).toBeDisabled();
    fireEvent.click(screen.getByRole('button',{name:'自訂日期確認'}));
    expect(open).toHaveBeenCalledOnce();
    expect(ordersMutationClient.applyServiceDates).toHaveBeenCalledTimes(1);
    expect(orderMutationFlowStore.getServiceDatesDraft(CASE)?.idempotencyKey).toBe(key);
  });
  it('after observed dates, a failed matching readback retries only reading, not writing', async () => {
    vi.mocked(ordersMutationClient.getServiceDates).mockResolvedValueOnce(query).mockResolvedValueOnce(query)
      .mockResolvedValue({...query, order_version:6, scheduling_version:5, current_version:3,current_dates:suggested});
    vi.mocked(orderTermsMutationClient.query).mockResolvedValueOnce(terms(sync)).mockRejectedValueOnce(new Error('媒合讀回失敗'))
      .mockResolvedValue(terms({...synced,status:'unchanged'},6));
    const { refreshed } = mount();
    fireEvent.click(await screen.findByRole('button',{name:'套用新版本並同步媒合方案'}));
    expect(await screen.findByText('媒合讀回失敗')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button',{name:'重新讀取確認結果'}));
    await waitFor(()=>expect(refreshed).toHaveBeenCalledTimes(1));
    expect(ordersMutationClient.applyServiceDates).toHaveBeenCalledTimes(1);
  });
  it('never overwrites an existing unsaved date selection', async () => {
    orderMutationFlowStore.setServiceDatesQueryReady(CASE, query);
    orderMutationFlowStore.updateServiceDatesSelection(CASE, suggested);
    const draft = orderMutationFlowStore.getServiceDatesDraft(CASE);
    mount();
    expect(await screen.findByRole('button',{name:'套用新版本並同步媒合方案'})).toBeDisabled();
    expect(orderMutationFlowStore.getServiceDatesDraft(CASE)).toBe(draft);
    expect(ordersMutationClient.applyServiceDates).not.toHaveBeenCalled();
  });
});

describe('matching plan warning routes', () => {
  const manual = {...sync, requires_date_reconfirmation: false};
  function mountWarning(input: MatchingPlanSync, targets = true) {
    const matching = vi.fn(), service = vi.fn(), intake = vi.fn(), contracts = vi.fn();
    render(<MatchingPlanSyncNotice caseNo={CASE} orderVersion={5} sync={input}
      onOpenMatching={matching} onRefreshed={vi.fn()} {...(targets ? {
        onOpenServiceDates: service, onOpenIntake: intake, onOpenContracts: contracts,
      } : {})} />);
    return { matching, service, intake, contracts };
  }

  it('accepts the structured reason code and legacy payloads through the strict public schema', () => {
    expect(MatchingPlanSyncSchema.parse({...manual, reason_code:'confirmed_dates_mismatch'})).toHaveProperty('reason_code', 'confirmed_dates_mismatch');
    expect(MatchingPlanSyncSchema.parse({...manual, reason_code:null})).toHaveProperty('reason_code', null);
    expect(MatchingPlanSyncSchema.parse(manual)).not.toHaveProperty('reason_code');
  });

  it.each([
    ['confirmed_dates_mismatch', '前往確認服務日期', 'service'],
    ['order_dates_incomplete', '前往核對服務需求', 'intake'],
    ['signing_or_commitment_locked', '前往查看契約與簽署', 'contracts'],
    ['multi_caregiver_or_missing_segments', '前往調整媒合方案', 'matching'],
    ['lock_or_plan_inconsistent', '前往調整媒合方案', 'matching'],
  ] as const)('routes %s by structured reason even without matching legacy text', (reason_code, label, target) => {
    const input = {...manual, reason:'測試後端提供的阻擋原因', reason_code};
    const callbacks = mountWarning(input);
    expect(screen.getByText('測試後端提供的阻擋原因')).toBeInTheDocument();
    expect(screen.queryByText('目前區段尚未完整涵蓋預期服務日，會影響契約生成。')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', {name:label}));
    for (const [key, callback] of Object.entries(callbacks)) expect(callback).toHaveBeenCalledTimes(key === target ? 1 : 0);
    expect(ordersMutationClient.applyServiceDates).not.toHaveBeenCalled();
  });

  it.each([
    ['已確認的服務日期與新日期不同，請先重新確認服務日期。', '前往確認服務日期', 'service'],
    ['訂單服務日期或排休方式尚未完整，請先核對。', '前往核對服務需求', 'intake'],
    ['本案已進入簽約或已確認服務，不可自動更換媒合方案。', '前往查看契約與簽署', 'contracts'],
    ['本案已登錄簽約日，不可自動變更媒合方案。', '前往查看契約與簽署', 'contracts'],
    ['無法識別的既有原因', '前往調整媒合方案', 'matching'],
  ] as const)('uses safe fallback routing for legacy reason %s', (reason, label, target) => {
    const callbacks = mountWarning({...manual, reason});
    fireEvent.click(screen.getByRole('button', {name:label}));
    expect(callbacks[target]).toHaveBeenCalledOnce();
  });

  it('falls back to the legacy recommendation callback when the target callback is unavailable', () => {
    const input = {...manual, reason_code:'order_dates_incomplete'};
    const {matching} = mountWarning(input, false);
    fireEvent.click(screen.getByRole('button', {name:'前往核對服務需求'}));
    expect(matching).toHaveBeenCalledOnce();
  });

  it('shows availability conflict details and suggests date validation or replacement without implying missing coverage', () => {
    const input = {...manual, status:'conflict' as const, reason_code:'caregiver_schedule_conflict', reason:'月嫂新檔期有衝突（2027-02-05），請調整媒合方案。'};
    const {matching} = mountWarning(input);
    expect(screen.getByText(input.reason)).toBeInTheDocument();
    expect(screen.getByText('請確認新服務日期或至推薦頁辦理換人。')).toBeInTheDocument();
    expect(screen.queryByText('目前區段尚未完整涵蓋預期服務日，會影響契約生成。')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', {name:'前往調整媒合方案'}));
    expect(matching).toHaveBeenCalledOnce();
  });

  it('keeps a one-click alignment only for a safe stale result', () => {
    const input = {...manual, status:'stale' as const, reason:'待對齊', reason_code:'dates_out_of_sync', can_align:true};
    mountWarning(input);
    expect(screen.getByRole('button', {name:'一鍵對齊媒合方案區段'})).toBeEnabled();
    expect(screen.getByText('目前媒合方案區段／檔期與訂單預期服務日期不一致，請先一鍵對齊後再核對或列印契約。')).toBeInTheDocument();
  });

  it('preserves the explicit date comparison with reconfirmation and routes the accompanying action safely', async () => {
    const input = {...sync, reason_code:'confirmed_dates_mismatch'};
    const callbacks = mountWarning(input);
    await screen.findByRole('button', {name:'套用新版本並同步媒合方案'});
    fireEvent.click(screen.getByRole('button', {name:'前往確認服務日期'}));
    expect(callbacks.service).toHaveBeenCalledOnce();
    expect(ordersMutationClient.applyServiceDates).not.toHaveBeenCalled();
  });
});
