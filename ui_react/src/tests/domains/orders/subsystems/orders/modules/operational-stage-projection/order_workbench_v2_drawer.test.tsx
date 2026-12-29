import { ordersMutationClient } from '../../../../../../../api/orders/order_mutation_client';
import { orderTermsMutationClient } from '../../../../../../../api/orders/order_terms_mutation_client';
import { OrderWorkbenchV2Drawer } from '../../../../../../../components/OrderWorkbenchV2Drawer';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  CORE_STAGE_CODES,
  SUBSTATUS_BY_STAGE_STATUS,
  substatusCodesForStage,
  type CoreStageBranchType,
  type CoreStageCode,
  type CoreStageStatus,
} from '../../../../../../../api/orders/order_core_stage_projection_schemas';
import type { OrderCoreStageProjectionQueryParams } from '../../../../../../../api/orders/order_core_stage_projection_client';
import { OrderWorkbenchV2Page } from '../../../../../../../pages/OrderWorkbenchV2Page';
import { adaptOrderSummaryPage } from '../../../../../../../adapters/orders/order_summary_adapter';
import { OrderConflictError } from '../../../../../../../api/orders/order_query_errors';

vi.mock('../../../../../../../components/OrderServiceDatesPanel', () => ({ OrderServiceDatesPanel: ({ completedCorrection }: { completedCorrection?: boolean }) => <p>{completedCorrection ? '完工更正月曆' : '服務日期工作區'}</p> }));
vi.mock('../../../../../../../components/OrderAssignmentPlanPanel', () => ({ OrderAssignmentPlanPanel: () => <p>排班工作區</p> }));
vi.mock('../../../../../../../components/OrderMultiCaregiverPlanPanel', () => ({
  OrderMultiCaregiverPlanPanel: ({ filters, onObserved }: { filters: Record<string, boolean>; onObserved?: () => void }) => <section aria-label="正式分段工作區">
    <p>分段下廚篩選：{String(filters.cooking)}</p>
    <button type="button" onClick={onObserved}>模擬分段方案正式回讀成功</button>
  </section>,
}));

vi.mock('../../../../../../../components/LineNotificationWorkStatus', async (original) => {
  const module = await original<typeof import('../../../../../../../components/LineNotificationWorkStatus')>();
  return {
    ...module,
    LineScopedNotificationStatus: ({ caseNo, onCommitted }: { caseNo?: string; onCommitted?: () => Promise<void> }) =>
      caseNo ? <button type="button" onClick={() => void onCommitted?.()}>模擬通知完成回讀</button> : null,
  };
});

vi.mock('../../../../../../../components/OrderCandidateContactStatusPanel', async (original) => {
  const module = await original<typeof import('../../../../../../../components/OrderCandidateContactStatusPanel')>();
  const ContactStatus = module.OrderCandidateContactStatusPanel;
  return {
    ...module,
    OrderCandidateContactStatusPanel: (props: Parameters<typeof ContactStatus>[0]) => <>
      <ContactStatus {...props} />
      <button type="button" onClick={props.onObserved}>模擬候選聯絡回讀完成</button>
    </>,
  };
});

const clientMocks = vi.hoisted(() => ({
  getCoreStageTimelines: vi.fn(),
  loadSummaries: vi.fn(),
  getOrderDetail: vi.fn(),
  getFormManagementContext: vi.fn(),
  getOrderTerms: vi.fn(),
  getAssignmentPlan: vi.fn(),
  historicalQuery: vi.fn(),
  historicalPreview: vi.fn(),
  historicalApply: vi.fn(),
}));

vi.mock('../../../../../../../components/OrderIntakeRepairPanel', () => ({
  OrderIntakeRepairPanel: ({ caseNo, orderStatus, summaryHref, onChanged }: { caseNo: string; orderStatus: string; summaryHref: string; onChanged?: () => void }) => (
    <section aria-label="正式補件入口">{caseNo}：{orderStatus}
      <a href={summaryHref}>前往補齊案件資料 →</a>
      <button type="button" onClick={onChanged}>模擬補件回讀</button>
    </section>
  ),
}));

vi.mock('../../../../../../../api/orders/order_core_stage_projection_client', () => ({
  orderCoreStageProjectionClient: {
    getCoreStageTimelines: clientMocks.getCoreStageTimelines,
  },
}));

vi.mock('../../../../../../../api/orders/order_query_client', () => ({
  loadAllOrderSummaries: clientMocks.loadSummaries,
  ordersQueryClient: {
    getOrderSummaries: vi.fn(),
    getOrderDetail: clientMocks.getOrderDetail,
    getFormManagementContext: clientMocks.getFormManagementContext,
    getOrderTerms: clientMocks.getOrderTerms,
    getAssignmentPlan: clientMocks.getAssignmentPlan,
  },
}));

vi.mock('../../../../../../../api/orders/historical_service_accounting_client', () => ({
  historicalServiceAccountingClient: {
    query: clientMocks.historicalQuery,
    preview: clientMocks.historicalPreview,
    apply: clientMocks.historicalApply,
  },
}));

const STAGE_LABELS: Readonly<Record<CoreStageCode, string>> = {
  intake_validation: '進件與資料完整性驗證',
  matching_pool: '建立候選月嫂池',
  caregiver_line_delivery: '詢問月嫂接案意願',
  caregiver_willingness_reply: '等待月嫂意願回覆',
  formal_recommendation: '推薦月嫂給客戶確認',
  external_signing_dispatch: '建立契約並送交外部簽署平台',
  deposit_settlement: '客戶定金核銷',
  external_signing_completion: '雙方外部簽署完成',
  confirmed_service_dates: '服務日期確認',
  formal_service: '排班與服務履約',
  service_completion: '完工／服務完成確認',
  client_settlement: '客戶端結算',
  staff_payout: '月嫂端結算',
};

function stage(
  code: CoreStageCode,
  status: CoreStageStatus,
  caseNo: string,
  blockers: readonly { code: string; message: string }[] = [],
  warnings: readonly { code: string; message: string }[] = [],
) {
  return {
    ordinal: CORE_STAGE_CODES.indexOf(code) + 1,
    code,
    label: STAGE_LABELS[code],
    owner: `owner-${code}`,
    status,
    substatus_code: SUBSTATUS_BY_STAGE_STATUS[code][status],
    source: {
      owner: `source-${code}`,
      identity: `${code}:${caseNo}`,
      version: 7,
    },
    occurred_at: null,
    blockers,
    warnings,
    available_read_actions: [],
    availability_reason: null,
  };
}

function timeline(
  caseNo: string,
  currentCode: CoreStageCode | null,
  options: {
    branch?: CoreStageBranchType;
    lifecycle?: string;
    currentStatus?: CoreStageStatus;
    blockers?: readonly { code: string; message: string }[];
    warnings?: readonly { code: string; message: string }[];
  } = {},
) {
  const branch = options.branch ?? 'normal';
  const currentStatus = options.currentStatus ?? 'in_progress';
  return {
    case_no: caseNo,
    base_revision: 3,
    lifecycle_status: options.lifecycle ?? '服務中',
    branch_type: branch,
    current_core_stage_code: currentCode,
    current_core_stage_ordinal: currentCode === null ? null : CORE_STAGE_CODES.indexOf(currentCode) + 1,
    core_stages: CORE_STAGE_CODES.map((code) => stage(
      code,
      code === currentCode ? currentStatus : 'completed',
      caseNo,
      code === currentCode ? options.blockers : [],
      code === currentCode ? options.warnings : [],
    )),
    source_projection_digest: 'd'.repeat(64),
  };
}

function stageCounts(overrides: Partial<Record<CoreStageCode, number>> = {}) {
  return Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, overrides[code] ?? 0]));
}

function page(
  items: unknown[],
  selectedStage?: CoreStageCode,
) {
  return {
    items,
    stage_counts: stageCounts(selectedStage ? { [selectedStage]: items.length } : {}),
    substatus_counts: selectedStage
      ? Object.fromEntries(substatusCodesForStage(selectedStage).map((code) => [code, 0]))
      : {},
    next_cursor: null,
    etag: 'e'.repeat(64),
  };
}

function detail(caseNo: string, clientName: string, actualStart: string | null = '2026-10-03') {
  return {
    case_no: caseNo,
    client_id: 88,
    staff_id: null,
    client_name: clientName,
    staff_name: null,
    order_status: '服務中',
    identity_status: '一般市民',
    cancel_reason: null,
    line_group_id: null,
    contract_identity: 'contract-1',
    actual_start_date: actualStart,
    actual_end_date: null,
    deposit_date: null,
    start_date: '2026-10-01',
    end_date: '2026-10-20',
    service_days: 20,
    service_hours_per_day: 9,
    deposit_service_days: null,
    floor_fee: 0,
    custom_rest_dates: null,
  };
}

function terms(caseNo: string, plannedStart = '2026-10-01') {
  return {
    case_no: caseNo,
    order_version: 12,
    scheduling_version: 13,
    scheduling_generation: 2,
    client_finance_version: 5,
    payroll_version: 6,
    service_data_locked: false,
    terms: {
      planned_start_date: plannedStart,
      service_days: 20,
      service_hours_per_day: 9,
      requires_cooking: null,
      floor_fee_ntd: 0,
      service_time: { start_time: null, end_time: null, end_day_offset: null },
    },
  };
}

function assignment(caseNo: string, staffId = 42) {
  return {
    case_no: caseNo,
    order_version: 12,
    scheduling_version: 13,
    scheduling_generation: 2,
    client_finance_version: 5,
    payroll_version: 6,
    contracted_service_days: 20,
    service_hours_per_day: 9,
    service_started: true,
    assignments: [{
      assignment_id: 501,
      candidate_key: null,
      staff_id: staffId,
      sequence: 1,
      assigned_start_date: '2026-10-01',
      assigned_end_date: '2026-10-20',
      official_service_dates: ['2026-10-01', '2026-10-02'],
      actual_hours: null,
      lineage_source_assignment_ids: [301, 302],
    }],
  };
}

function summaryPage() {
  return { items: [], next_cursor: null, etag: 'f'.repeat(64) };
}

function cardFor(caseNo: string): HTMLElement {
  const card = screen.getByText(caseNo).closest('tr');
  if (!(card instanceof HTMLElement)) throw new Error(`找不到 ${caseNo} 案件列`);
  return card;
}

function setOwnerFacts(caseNo: string, clientName = '林小芳', staffId = 42) {
  clientMocks.getOrderDetail.mockResolvedValue(detail(caseNo, clientName));
  clientMocks.getOrderTerms.mockResolvedValue(terms(caseNo));
  clientMocks.getAssignmentPlan.mockResolvedValue(assignment(caseNo, staffId));
}

describe('待辦看板 唯讀工作 Drawer', () => {
  beforeEach(() => {
    Object.values(clientMocks).forEach((mock) => mock.mockReset());
    clientMocks.loadSummaries.mockResolvedValue(summaryPage());
    clientMocks.getFormManagementContext.mockImplementation(async (caseNo: string) => ({
      case_no: caseNo, service_time: '舊來源時間', service_type: '連續服務', city: '測試縣市',
      delivery_type: null, residence_type: null, identity_status: '一般市民',
    }));
  });

  it.each([
    { quotas: [{ service_days: 24, daily_hours: '13' }, { service_days: 20, daily_hours: '8' }],
      expected: '44 日 · 分段合計 472 小時（24日×13h＋20日×8h）' },
    { quotas: [{ service_days: 20, daily_hours: '8' }, { service_days: 24, daily_hours: '13' }],
      expected: '44 日 · 分段合計 472 小時（20日×8h＋24日×13h）' },
    { quotas: [{ service_days: 44, daily_hours: '13' }], expected: '44 日 · 每日 13 小時' },
    { quotas: [{ service_days: 24, daily_hours: '13' }, { service_days: 20, daily_hours: '13' }],
      expected: '44 日 · 每日 13 小時' },
    { quotas: undefined, expected: '44 日 · 每日 13 小時' },
  ])('顯示案件分段服務量，並保留單一時數摘要：$expected', async ({ quotas, expected }) => {
    const caseNo = 'CASE-SEGMENTED-SUMMARY';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'intake_validation', { lifecycle: '洽談中' })]));
    setOwnerFacts(caseNo, '測試客戶');
    clientMocks.getOrderDetail.mockResolvedValue({
      ...detail(caseNo, '測試客戶'), service_days: 44, service_hours_per_day: Number(quotas?.[0]?.daily_hours ?? 13),
      ...(quotas ? { service_day_quotas: quotas } : {}),
    });
    // The selected order detail is independently readable even if terms need repair.
    clientMocks.getOrderTerms.mockRejectedValue(new Error('測試條件待補件'));
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    const region = await screen.findByRole('region', { name: '案件 CASE-SEGMENTED-SUMMARY' });
    await waitFor(() => expect(region.querySelector('.order-case-context')).toHaveTextContent(expected));
  });

  it.each([
    { days: 30, quotas: [{ service_days: 24, daily_hours: '13' }, { service_days: 6, daily_hours: '8' }],
      expected: '30 日 · 分段合計 360 小時（24日×13h＋6日×8h）' },
    { days: 30, quotas: [{ service_days: 20, daily_hours: '8' }, { service_days: 10, daily_hours: '13' }],
      expected: '30 日 · 分段合計 290 小時（20日×8h＋10日×13h）' },
    { days: 30, quotas: [{ service_days: 24, daily_hours: '13' }, { service_days: 20, daily_hours: '8' }],
      expected: '目前 30 日 · 原約定分段 44 日／472 小時（現行分段待核對）' },
    { days: 30, quotas: [{ service_days: 24, daily_hours: '13' }, { service_days: 20, daily_hours: '13' }],
      expected: '目前 30 日 · 原約定分段 44 日／572 小時（現行分段待核對）' },
  ])('提前結束只能以正式縮短回讀顯示現行量，否則標明原約定：$expected', async ({ days, quotas, expected }) => {
    const caseNo = 'CASE-SHORTENED-SUMMARY';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'formal_service')]));
    setOwnerFacts(caseNo, '測試客戶');
    clientMocks.getOrderDetail.mockResolvedValue({
      ...detail(caseNo, '測試客戶'), service_days: days, service_hours_per_day: Number(quotas[0].daily_hours),
      service_day_quotas: quotas,
    });
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    const region = await screen.findByRole('region', { name: '案件 CASE-SHORTENED-SUMMARY' });
    await waitFor(() => expect(region.querySelector('.order-case-context')).toHaveTextContent(expected));
  });

  it.each([
    { readback: false, quotas: [{ service_days: 1, daily_hours: '13' }, { service_days: 1, daily_hours: '8' }] },
    { readback: true, quotas: [{ service_days: 1, daily_hours: '13' }, { service_days: 1, daily_hours: '8' }] },
    { readback: false, quotas: [{ service_days: 1, daily_hours: '13' }, { service_days: 2, daily_hours: '13' }] },
  ])('多段案件逐日工時以正式回讀為準；缺逐日工時及待核對不套第一段 (readback=$readback)', async ({ readback, quotas }) => {
    const caseNo = 'CASE-SEGMENTED-ATTRIBUTION';
    const dates = ['2099-11-25', '2099-11-26'];
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'formal_service', { lifecycle: '訂單成立' })]));
    setOwnerFacts(caseNo, '測試客戶');
    clientMocks.getOrderDetail.mockResolvedValue({
      ...detail(caseNo, '測試客戶', dates[0]), order_status: '訂單成立', service_days: 2, service_hours_per_day: 13,
      service_day_quotas: quotas,
    });
    const assigned = assignment(caseNo);
    clientMocks.getAssignmentPlan.mockResolvedValue({
      ...assigned, service_started: false, contracted_service_days: 2,
      assignments: [{ ...assigned.assignments[0], official_service_dates: dates, assigned_start_date: dates[0], assigned_end_date: dates[1] }],
    });
    const query = vi.spyOn(ordersMutationClient, 'getServiceDates').mockResolvedValue({
      case_no: caseNo, order_version: 12, scheduling_version: 13, contracted_service_days: 2,
      suggested_dates: [], selectable_dates: dates, current_version: null, current_dates: [],
      effective_service_dates: dates, bound_staff: [], arrangement_pending: false,
      ...(readback ? { date_adjustment: {
        days: dates.map((service_date, index) => ({ service_date, staff_id: 42, hours_override: null, service_hours: [13, 8][index] })),
        staff: [{ staff_id: 42, staff_name: '測試月嫂' }], pairs: [], total_hours: 21, contracted_daily_hours: 13, first_schedule_days: [],
      } } : {}),
    });
    try {
      render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" openUpcomingStaffing onClose={vi.fn()} />);
      const panel = await screen.findByRole('region', { name: '多月嫂排班' });
      expect(await within(panel).findByText(/已分配 2／2 日/)).toBeVisible();
      await waitFor(() => expect(query).toHaveBeenCalled());
      if (readback) {
        expect(await within(panel).findByText(/已分配 2／2 日 · 總計 21 小時/)).toBeVisible();
      } else {
        await act(async () => { await Promise.resolve(); });
        expect(within(panel).queryByText(/總計 26 小時/)).not.toBeInTheDocument();
      }
    } finally { query.mockRestore(); }
  });

  it('shows one case-level sync warning and refreshes facts after one-click safe alignment', async () => {
    const caseNo = 'CASE-STALE-MATCH';
    const observed = vi.fn();
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'intake_validation', {lifecycle:'洽談中'})]));
    setOwnerFacts(caseNo);
    const stale = {status:'stale' as const, reason:'單一月嫂日期尚未對齊',expected_service_dates:['2026-10-01','2026-10-02'],matching_service_dates:['2026-10-03','2026-10-04'],can_align:true,plan_id:7,plan_version:1,matching_segment_id:8};
    const fresh = {...stale,status:'unchanged' as const,reason:null,matching_service_dates:stale.expected_service_dates,can_align:false,plan_id:9,plan_version:2,matching_segment_id:10};
    clientMocks.getOrderTerms.mockResolvedValueOnce({...terms(caseNo),matching_plan_sync:stale})
      .mockResolvedValue({...terms(caseNo),matching_plan_sync:fresh});
    const align = vi.spyOn(orderTermsMutationClient,'syncMatchingPlan').mockResolvedValue({...fresh,status:'synced'});
    const read = vi.spyOn(orderTermsMutationClient,'query').mockResolvedValue({...terms(caseNo),matching_plan_sync:fresh});
    try {
      render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} onObserved={observed}/>);
      const banner = await screen.findByRole('alert',{name:'媒合方案日期同步'});
      const button = within(banner).getByRole('button',{name:'一鍵對齊媒合方案區段'});
      await waitFor(()=>expect(button).toBeEnabled());
      fireEvent.click(button);
      await waitFor(()=>expect(observed).toHaveBeenCalledTimes(1));
      expect(align).toHaveBeenCalledWith(caseNo,{expected_order_version:12,expected_plan_id:7,expected_plan_version:1},expect.objectContaining({idempotencyKey:expect.stringMatching(/^[a-f0-9-]{36}$/i)}));
      await screen.findByText(/已同步更新媒合方案區段至/);
      expect(screen.queryByRole('alert',{name:'媒合方案日期同步'})).not.toBeInTheDocument();
      await waitFor(()=>expect(clientMocks.getOrderTerms).toHaveBeenCalledTimes(2));
    } finally {align.mockRestore();read.mockRestore();}
  });

  it.each([
    ['confirmed_dates_mismatch', '前往確認服務日期', /確認服務日期與排班/],
    ['order_dates_incomplete', '前往核對服務需求', /確認客戶與服務需求/],
    ['signing_or_commitment_locked', '前往查看契約與簽署', /辦理契約與簽署/],
  ] as const)('opens the correct work group for %s', async (reason_code, label, groupName) => {
    const caseNo = 'CASE-ROUTE-' + reason_code;
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', {lifecycle:'洽談中'})]));
    setOwnerFacts(caseNo);
    clientMocks.getOrderTerms.mockResolvedValue({...terms(caseNo), matching_plan_sync: {
      status:'manual_required', reason:'測試後端阻擋原因', reason_code,
      expected_service_dates:['2026-10-01','2026-10-02'], matching_service_dates:['2026-10-03','2026-10-04'],
      can_align:false, plan_id:7, plan_version:1, matching_segment_id:8,
    }});
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} onObserved={vi.fn()}/>);
    const banner = await screen.findByRole('alert',{name:'媒合方案日期同步'});
    const button = within(banner).getByRole('button',{name:label});
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByRole('button',{name:groupName})).toHaveAttribute('aria-current','page'));
  });

  it('通知回讀不刷新案件核心、契約與正式排班', async () => {
    const caseNo = 'CASE-LOCAL-NOTICE';
    const observed = vi.fn();
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' })]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} onObserved={observed} />);
    const button = await screen.findByRole('button', { name: '模擬通知完成回讀' });
    const reads = [clientMocks.getCoreStageTimelines, clientMocks.getOrderDetail, clientMocks.getOrderTerms, clientMocks.getAssignmentPlan];
    const count = reads.map(read => read.mock.calls.length);
    fireEvent.click(button);
    await act(async () => {});
    expect(reads.map(read => read.mock.calls.length)).toEqual(count);
    expect(observed).not.toHaveBeenCalled();
  });

  it('候選聯絡回讀只刷新同案進度，不重抓訂單明細、條件或班表', async () => {
    const caseNo = 'CASE-LOCAL-CONTACT';
    const observed = vi.fn();
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' })]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} onObserved={observed} />);
    const button = await screen.findByRole('button', { name: '模擬候選聯絡回讀完成' });
    const reads = [clientMocks.getOrderDetail, clientMocks.getOrderTerms, clientMocks.getAssignmentPlan];
    const before = reads.map(read => read.mock.calls.length);
    const timelineReads = clientMocks.getCoreStageTimelines.mock.calls.length;
    fireEvent.click(button);
    await waitFor(() => expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(timelineReads + 1));
    expect(clientMocks.getCoreStageTimelines).toHaveBeenLastCalledWith(
      { case_no: caseNo, page_size: 1, lifecycle_scope: 'all' }, expect.anything(),
    );
    expect(reads.map(read => read.mock.calls.length)).toEqual(before);
    expect(observed).toHaveBeenCalledWith('matching');
  });

  it.each(['normal', 'cancelled'] as const)('案件動作區在 %s 案件都可帶入建立新非市民案', async (branch) => {
    const caseNo = 'CASE-SOURCE-ENTRY';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { branch, lifecycle: branch === 'cancelled' ? '訂單取消' : '洽談中' })]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType={branch} onClose={vi.fn()} />);
    const entry = await screen.findByRole('button', { name: '以此案資料建立非市民新案' });
    await waitFor(() => expect(entry).toBeEnabled());
    fireEvent.click(entry);
    expect(window.location.hash).toBe(`#clients?tab=applications&source_case=${encodeURIComponent(caseNo)}`);
    window.history.replaceState(null, '', '/');
  });

  it('既有問題深連結只開啟同案候選月嫂',async()=>{
    const caseNo='CASE-QUESTION';window.history.replaceState(null,'',`#order-workbench-v2?case=${caseNo}&work=matching&question=73`);
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo,'matching_pool',{lifecycle:'洽談中'})]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()}/>);
    expect(await screen.findByRole('button',{name:'候選月嫂'})).toHaveAttribute('aria-pressed','true');
    expect(screen.queryByRole('region',{name:'指定問題作業'})).not.toBeInTheDocument();
    expect(screen.queryByRole('button',{name:'確認資訊與調整條件'})).not.toBeInTheDocument();
    window.history.replaceState(null,'','/');
  });

  it('provides a multi-caregiver entry in candidate inquiry and forwards matching filters', async () => {
    const caseNo = 'CASE-MULTI-ENTRY';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' })]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    const entry = await screen.findByRole('button', { name: '多月嫂分段' });
    expect(screen.queryByRole('region', { name: '正式分段工作區' })).not.toBeInTheDocument();
    fireEvent.click(entry);
    expect(entry).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('region', { name: '正式分段工作區' })).toBeVisible();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByText('分段下廚篩選：false')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('checkbox', { name: '下廚料理' }));
    expect(screen.getByText('分段下廚篩選：true')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '候選月嫂' }));
    expect(screen.getByRole('button', { name: '候選月嫂' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('hands off to customer-confirmation preparation only after the segmented plan was read back', async () => {
    const caseNo = 'CASE-MULTI-HANDOFF';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' })]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    fireEvent.click(await screen.findByRole('button', { name: '多月嫂分段' }));
    expect(screen.getByRole('heading', { name: '尋找月嫂與詢問意願' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '模擬分段方案正式回讀成功' }));
    expect(await screen.findByRole('heading', { name: '推薦月嫂給客戶確認' })).toBeInTheDocument();
    expect(screen.queryByText('多月嫂接續方案')).not.toBeInTheDocument();
  });

  it('上方集中資料編輯入口，進件摘要導向名冊且不重複表單', async () => {
    const caseNo = 'CASE-STEP-CONTEXT';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'intake_validation')]));
    setOwnerFacts(caseNo);
    const view = render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    await screen.findByRole('region', { name: '正式補件入口' });
    expect(screen.queryByText('訂單異動申請紀錄')).not.toBeInTheDocument();
    expect(screen.queryByText('查看十三階段紀錄')).not.toBeInTheDocument();
    const summary = screen.getByRole('region', { name: '案件摘要' });
    const recordsRegion = screen.getByRole('region', { name: '案件聯絡、服務資料與 LINE 歷程' });
    const body = view.container.querySelector('.order-case-task-body') as HTMLElement;
    const records = within(summary).getByRole('button', { name: '查看相關資料與通知紀錄' });
    expect(summary.querySelector('.order-case-context > span:first-child')).toHaveTextContent(`案件編號${caseNo}`);
    expect(within(summary).getByRole('link', { name: '編輯客戶與訂單資料 →' })).toHaveAttribute('href', `#clients?case=${caseNo}&from=workbench`);
    expect(clientMocks.getFormManagementContext).not.toHaveBeenCalled();
    expect(within(body).queryByText('確認基本服務需求；待補資料與可先辦事項分開處理。')).not.toBeInTheDocument();
    expect(within(body).queryByRole('region', { name: '本步驟相關資料' })).not.toBeInTheDocument();
    expect(within(body).queryByRole('link', { name: '編輯客戶與訂單資料 →' })).not.toBeInTheDocument();
    fireEvent.click(records);
    expect(await within(recordsRegion).findByText('測試縣市')).toBeInTheDocument();
    expect(within(summary).queryByText('測試縣市')).not.toBeInTheDocument();
    expect(clientMocks.getFormManagementContext).toHaveBeenCalledWith(caseNo, { signal: expect.any(AbortSignal) });
    fireEvent.click(within(summary).getByRole('button', { name: '收起相關資料與通知紀錄' }));
    expect(within(recordsRegion).queryByRole('heading', { name: '客戶服務資料' })).not.toBeInTheDocument();
    expect(within(body).getByRole('region', { name: '正式補件入口' })).toBeVisible();
  });

  it('回讀後依正式進度接續目前待辦，原摘要保持掛載', async () => {
    const caseNo = 'CASE-INTAKE-ADVANCE';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'intake_validation', { lifecycle: '待補件' })]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    const intake = await screen.findByRole('region', { name: '正式補件入口' });
    expect(within(intake).getByRole('link')).toHaveAttribute('href', `#clients?case=${caseNo}&field=intake&from=workbench`);
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' })]));
    fireEvent.click(within(intake).getByRole('button', { name: '模擬補件回讀' }));
    await waitFor(() => expect(screen.getByRole('button', { name: /尋找月嫂與詢問意願/ })).toHaveAttribute('aria-current', 'page'));
    expect(intake).toBeInTheDocument();
    expect(intake).not.toBeVisible();
    expect(screen.getByRole('heading', { name: '尋找月嫂與詢問意願', level: 2 })).toBeInTheDocument();
  });

  it('重新查詢不拉走使用者手動查閱的工作，可返回目前待辦', async () => {
    const caseNo = 'CASE-MANUAL-GROUP';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'intake_validation', { lifecycle: '洽談中' })]));
    clientMocks.getOrderTerms.mockRejectedValue(new Error('服務条件尚未齊備'));
    clientMocks.getOrderDetail.mockResolvedValue(detail(caseNo, '測試客戶'));
    clientMocks.getAssignmentPlan.mockResolvedValue(assignment(caseNo, 42));
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    await screen.findByRole('region', { name: '正式補件入口' });
    fireEvent.click(screen.getByRole('button', { name: /辦理契約與簽署/ }));
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' })]));
    fireEvent.click(screen.getByRole('button', { name: '模擬補件回讀', hidden: true }));
    await waitFor(() => expect(screen.getByText('洽談中')).toBeInTheDocument());
    await waitFor(() => expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('button', { name: /辦理契約與簽署/ })).toHaveAttribute('aria-current', 'page');
    fireEvent.click(screen.getByRole('button', { name: '回到目前待辦' }));
    await waitFor(() => expect(screen.getByRole('button', { name: /尋找月嫂與詢問意願/ })).toHaveAttribute('aria-current', 'page'));
  });

  it('keeps an explicitly opened recommendation when the suggested work changes underneath it', async () => {
    const caseNo = 'CASE-KEEP-RECOMMENDATION';
    const { getCoreStageTimelines } = clientMocks;
    getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'intake_validation', { lifecycle: '洽談中' })]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    await screen.findByRole('region', { name: '正式補件入口' });
    const refresh = screen.getByRole('button', { name: '模擬補件回讀' });
    const showRecommendation = () => screen.getByRole('button', { name: /推薦月嫂給客戶確認/ });

    getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'formal_recommendation', { lifecycle: '洽談中' })]));
    fireEvent.click(refresh);
    await waitFor(() => expect(showRecommendation()).toHaveAttribute('aria-current', 'page'));
    fireEvent.click(showRecommendation());

    getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' })]));
    fireEvent.click(refresh);
    await screen.findByRole('button', { name: '回到目前待辦' });
    expect(showRecommendation()).toHaveAttribute('aria-current', 'page');
    fireEvent.click(screen.getByRole('button', { name: '回到目前待辦' }));
    expect(screen.getByRole('button', { name: /尋找月嫂與詢問意願/ })).toHaveAttribute('aria-current', 'page');
  });

  it('顯示未填每日時數的正式查詢阻塞，不以空白條件或進度推進掩蓋缺件', async () => {
    const caseNo = 'CASE-MISSING-HOURS';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'intake_validation', {
      lifecycle: '洽談中', blockers: [{ code: 'orders_terms_missing', message: '缺少欄位：服務時間。' }],
    })]));
    clientMocks.getOrderTerms.mockRejectedValue(new OrderConflictError('Orders Terms request was rejected.', null, [], 'order_terms_service_hours_per_day_required'));
    clientMocks.getOrderDetail.mockRejectedValue(new Error('detail_unavailable'));
    clientMocks.getAssignmentPlan.mockResolvedValue(assignment(caseNo, 42));
    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);
    expect(await screen.findByRole('region', { name: '正式補件入口' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /確認客戶與服務需求/ })).toHaveAttribute('aria-current', 'page');
    expect(screen.getByText('缺少欄位：服務時間。')).toBeInTheDocument();
  });

  it('訂金待辦進入服務安排，不再顯示重複收款步驟或舊放行表單', async () => {
    const caseNo = 'CASE-DEPOSIT-OVERRIDE';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([
      timeline(caseNo, 'deposit_settlement', { lifecycle: '洽談中' }),
    ]));
    setOwnerFacts(caseNo);

    render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" onClose={vi.fn()} />);

    await screen.findByRole('heading', { name: '確認服務日期與排班' });
    expect(screen.getByRole('region', { name: '訂金鎖狀態' })).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: '一般市民訂金未付人工放行' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /客戶收款與月嫂結算/ })).not.toBeInTheDocument();
  });

  it.each(['Enter', ' '])('案件列可用 %s 開啟案件處理', async (key) => {
    const caseNo = 'CASE-CARD-KEYBOARD';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([
      timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' }),
    ]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Page />);
    const card = await screen.findByRole('row', { name: `開啟案件 ${caseNo} 案件處理` });
    expect(card).toHaveAttribute('tabindex', '0');
    expect(card).toHaveAttribute('aria-disabled', 'false');
    card.focus();
    fireEvent.keyDown(card, { key });
    const work = await screen.findByRole('region', { name: `案件 ${caseNo}` });
    expect(within(work).getByRole('heading', { name: '案件處理', level: 1 })).toBeInTheDocument();
  });

  it('資料未補齊使 detail 不可用時仍依正式 intake projection 開啟補件入口', async () => {
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([
      timeline('CASE-INCOMPLETE', 'intake_validation', { lifecycle: '待補件' }),
    ]));
    clientMocks.getOrderDetail.mockRejectedValue(new Error('order_detail_projection_invalid'));
    clientMocks.getOrderTerms.mockRejectedValue(new Error('terms_unavailable'));
    clientMocks.getAssignmentPlan.mockRejectedValue(new Error('assignment_unavailable'));
    render(<OrderWorkbenchV2Drawer caseNo="CASE-INCOMPLETE" branchType="normal" onClose={() => {}} />);
    expect(await screen.findByRole('region', { name: '正式補件入口' })).toHaveTextContent('CASE-INCOMPLETE：待補件');
    expect(screen.queryByText('客戶與訂單資料暫時無法取得。')).not.toBeInTheDocument();
    expect(screen.queryByText('服務條件尚未就緒')).not.toBeInTheDocument();
  });

  it('由名冊返回時以正式查詢開啟相同案件的最新待辦，關閉後清除深連結', async () => {
    const caseNo = 'CASE-REGISTRY-RETURN';
    window.location.hash = `#order-workbench-v2?case=${caseNo}`;
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([timeline(caseNo, 'matching_pool', { lifecycle: '洽談中' })]));
    setOwnerFacts(caseNo);
    render(<OrderWorkbenchV2Page />);
    const work = await screen.findByRole('region', { name: `案件 ${caseNo}` });
    await within(work).findByRole('heading', { name: '尋找月嫂與詢問意願', level: 2 });
    expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledWith({ lifecycle_scope: 'all', case_no: caseNo, page_size: 1 }, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    fireEvent.click(within(work).getByRole('button', { name: '← 返回待辦看板' }));
    await waitFor(() => expect(window.location.hash).toBe('#order-workbench-v2'));
    window.location.hash = '';
  });

  it('keeps known name and dates from the matching case summary when incomplete terms prevent detail reads', async () => {
    const caseNo = 'CASE-INCOMPLETE';
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([
      timeline(caseNo, 'intake_validation', { lifecycle: '待補件' }),
    ]));
    clientMocks.getOrderDetail.mockRejectedValue(new Error('order_detail_projection_invalid'));
    clientMocks.getOrderTerms.mockRejectedValue(new Error('terms_unavailable'));
    clientMocks.getAssignmentPlan.mockRejectedValue(new Error('assignment_unavailable'));
    const summary = adaptOrderSummaryPage({ items: [{
      case_no: caseNo, client_name: '已登錄客戶', order_status: '待補件',
      staff_name: null, identity_status: null, start_date: '2026-11-01', end_date: null,
      actual_start_date: null, actual_end_date: null, service_days: null,
      total_employer_self_pay_payable: null,
    }], next_cursor: null, etag: 'f'.repeat(64) }).items[0]!;
    const { container, rerender } = render(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" summary={summary} onClose={() => {}} />);
    await screen.findByRole('region', { name: '正式補件入口' });
    const header = container.querySelector('.order-case-context')!;
    expect(header).toHaveTextContent('已登錄客戶');
    expect(header).toHaveTextContent('2026-11-01');
    expect(header).toHaveTextContent('待補服務天數');
    expect(header).not.toHaveTextContent('讀取失敗');
    rerender(<OrderWorkbenchV2Drawer caseNo={caseNo} branchType="normal" summary={{ ...summary, id: 'ANOTHER-CASE' }} onClose={() => {}} />);
    expect(header).not.toHaveTextContent('已登錄客戶');
    expect(header).toHaveTextContent('讀取失敗');
  });

  it('由案件列開啟／關閉，並只用正式 GET owner facts 與 core-stage projection 呈現案件、服務、派案、13 階、notice 與 lineage', async () => {
    const row = timeline('CASE-DRAWER', 'confirmed_service_dates', {
      currentStatus: 'blocked',
      blockers: [{ code: 'service_blocked', message: '排班尚未完成' }],
      warnings: [{ code: 'service_warning', message: '確認服務開始資訊' }],
    });
    clientMocks.getCoreStageTimelines.mockImplementation(async (params: OrderCoreStageProjectionQueryParams) => (
      params.case_no === 'CASE-DRAWER'
        ? page([row])
        : page([row], params.stage)
    ));
    setOwnerFacts('CASE-DRAWER');
    clientMocks.getOrderDetail.mockResolvedValue({ ...detail('CASE-DRAWER', '林小芳'), staff_id: 42, staff_name: '正式月嫂甲' });

    render(<OrderWorkbenchV2Page />);
    await waitFor(() => expect(screen.getByText('CASE-DRAWER')).toBeInTheDocument());

    fireEvent.click(within(cardFor('CASE-DRAWER')).getByText('CASE-DRAWER'));
    const dialog = await screen.findByRole('region', { name: '案件 CASE-DRAWER' });

    await waitFor(() => expect(within(dialog).getAllByText('林小芳').length).toBeGreaterThan(0));
    const caseContext = dialog.querySelector('.order-case-context');
    expect(caseContext).toHaveTextContent('約定服務開始日2026-10-01');
    expect(caseContext).toHaveTextContent('實際開始2026-10-03');
    fireEvent.click(within(dialog).getByRole('button', { name: /確認服務日期與排班/ }));
    expect(within(dialog).getAllByText('2026-10-01').length).toBeGreaterThan(0);
    expect(caseContext).toHaveTextContent('20 日');
    expect(within(dialog).getAllByText('2026-10-03').length).toBeGreaterThan(0);
    expect(within(caseContext as HTMLElement).getByText('服務月嫂').parentElement).toHaveTextContent(/^服務月嫂未設定 正式月嫂甲$/);
    expect(within(dialog).getByText('服務日期工作區')).toBeVisible();
    expect(within(dialog).queryByText(/lineage_source_assignment_ids/)).not.toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: /確認客戶與服務需求/ }));
    expect(within(dialog).queryByText('查看十三階段紀錄')).not.toBeInTheDocument();
    expect(within(dialog).queryByText(/source_projection_digest/)).not.toBeInTheDocument();

    expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledWith(
      expect.objectContaining({
        lifecycle_scope: 'all',
        case_no: 'CASE-DRAWER',
      }),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    const drawerQuery = clientMocks.getCoreStageTimelines.mock.calls.find(
      ([params]) => params.case_no === 'CASE-DRAWER',
    );
    expect(drawerQuery?.[0]).not.toHaveProperty('branch_type');
    expect(clientMocks.getOrderDetail).toHaveBeenCalledWith('CASE-DRAWER', expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(clientMocks.getOrderTerms).toHaveBeenCalledWith('CASE-DRAWER', expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(clientMocks.getAssignmentPlan).toHaveBeenCalledWith('CASE-DRAWER', expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(clientMocks.historicalQuery).not.toHaveBeenCalled();
    expect(clientMocks.historicalPreview).not.toHaveBeenCalled();
    expect(clientMocks.historicalApply).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: '← 返回待辦看板' }));
    await waitFor(() => expect(screen.queryByRole('region', { name: '案件 CASE-DRAWER' })).not.toBeInTheDocument());
  });

  it('歷史支線把歷史配對明確隔離在「歷史來源證據」，不冒充目前正式派案或服務期間', async () => {
    const normal = timeline('CASE-NORMAL', 'intake_validation');
    const historical = timeline('CASE-HISTORY', null, {
      branch: 'historical',
      lifecycle: '歷史訂單－服務完成',
    });
    clientMocks.getCoreStageTimelines.mockImplementation(async (params: OrderCoreStageProjectionQueryParams) => {
      if (params.case_no === 'CASE-HISTORY') return page([historical]);
      if (params.workbench_scope === 'completed') return page([historical]);
      return page([normal], params.stage);
    });
    setOwnerFacts('CASE-HISTORY', '正式客戶', 99);
    clientMocks.getOrderDetail.mockResolvedValue({ ...detail('CASE-HISTORY', '正式客戶'), staff_id: 99, staff_name: '正式月嫂乙' });
    clientMocks.historicalQuery.mockResolvedValue({
      case_no: 'CASE-HISTORY',
      lifecycle_status: '歷史訂單－服務完成',
      lifecycle_version: 1,
      adoption_receipt_id: 9,
      adoption_source_identity: 'excel:legacy-orders:row-17',
      historical_day_revision: 2,
      client_finance_version: 3,
      payroll_version: 4,
      contracted_service_days: 18,
      service_hours_per_day: 9,
      contractual_floor_fee_ntd: 0,
      client_identity_status: '一般市民',
      assignments: [{
        assignment_identity: 'legacy-pairing:77',
        staff_id: 77,
        staff_name: '歷史月嫂',
        policy_version: 'v1',
        policy_kind: 'citizen',
        hourly_rate_ntd: 200,
      }],
    });

    render(<OrderWorkbenchV2Drawer caseNo="CASE-HISTORY" branchType="historical" workbenchScope="completed" onClose={vi.fn()} />);

    const dialog = await screen.findByRole('region', { name: '案件 CASE-HISTORY' });
    expect(within(dialog).queryByRole('heading', { name: '13 階段正式進度' })).not.toBeInTheDocument();
    expect(within(dialog).queryByTestId('drawer-core-stage')).not.toBeInTheDocument();
    await within(dialog).findByRole('heading', { name: '服務完工' });
    const assignmentSection = dialog.querySelector('.order-case-context')! as HTMLElement;
    await waitFor(() => expect(within(assignmentSection).getByText('服務月嫂').parentElement).toHaveTextContent(/^服務月嫂未設定 正式月嫂乙$/));
    expect(clientMocks.historicalQuery).not.toHaveBeenCalled();
    fireEvent.click(await within(dialog).findByRole('button', { name: '查看歷史服務與帳務' }));
    const historicalRegion = within(dialog).getByRole('heading', { name: '歷史服務資料' }).closest('section')!;
    await waitFor(() => expect(within(historicalRegion).getByText(/歷史月嫂/)).toBeInTheDocument());
    expect(within(assignmentSection).queryByText(/歷史月嫂/)).not.toBeInTheDocument();
    expect(within(historicalRegion).getByText(/不代表目前已確認的服務安排/)).toBeInTheDocument();
    expect(within(historicalRegion).queryByText('excel:legacy-orders:row-17')).not.toBeInTheDocument();
    expect(clientMocks.historicalQuery).toHaveBeenCalledWith('CASE-HISTORY');
    expect(clientMocks.historicalPreview).not.toHaveBeenCalled();
    expect(clientMocks.historicalApply).not.toHaveBeenCalled();
  });

  it.each([
    ['completed', 'normal', '訂單完成'],
    ['cancelled', 'cancelled', '訂單取消'],
  ] as const)('%s 案件抽屜不顯示13步驟', async (scope, branch, lifecycle) => {
    const row = timeline('CASE-TERMINAL', null, { branch, lifecycle });
    clientMocks.getCoreStageTimelines.mockResolvedValue(page([row]));
    setOwnerFacts('CASE-TERMINAL', '測試客戶', 99);
    render(<OrderWorkbenchV2Drawer caseNo="CASE-TERMINAL" branchType={branch} workbenchScope={scope} onClose={vi.fn()} />);
    const dialog = await screen.findByRole('region', { name: '案件 CASE-TERMINAL' });
    expect(within(dialog).queryByRole('heading', { name: '13 階段正式進度' })).not.toBeInTheDocument();
    await waitFor(() => expect(within(dialog).getByRole('heading', { name: scope === 'completed' ? '服務完工' : '案件處理紀錄' })).toBeInTheDocument());
    expect(within(dialog).queryByTestId('drawer-core-stage')).not.toBeInTheDocument();
    if (scope === 'completed') {
      fireEvent.click(within(dialog).getByRole('button', { name: /4 辦理契約與簽署/ }));
      expect(within(dialog).getByRole('region', { name: '完工案件操作說明' })).toHaveTextContent('本案服務已完成');
      fireEvent.click(within(dialog).getByRole('button', { name: '返回服務完工' }));
      expect(within(dialog).getByRole('region', { name: '服務完工摘要' })).toBeVisible();
      expect(within(dialog).queryByRole('region', { name: '案件 CASE-TERMINAL 排班日期更正' })).not.toBeInTheDocument();
      expect(within(dialog).queryByRole('button', { name: '前往排班更正完工日期' })).not.toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole('button', { name: '更正完工服務日期' }));
      expect(within(dialog).getByText('完工更正月曆')).toBeVisible();
      expect(within(dialog).getByRole('heading', { name: '現行服務日期' })).toBeVisible();
      expect(within(dialog).queryByRole('navigation', { name: '服務安排步驟' })).not.toBeInTheDocument();
      expect(within(dialog).queryByText('排班工作區')).not.toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole('button', { name: '返回完工摘要' }));
      expect(within(dialog).getByRole('region', { name: '服務完工摘要' })).toBeVisible();
      expect(within(dialog).queryByRole('button', { name: '預覽更正' })).not.toBeInTheDocument();
    }
  });

  it.each(['案件連結', '待辦清單'])('由%s進入時，typed query 失敗保留正式階段；返回後晚到的回應不會重開案件', async (entry) => {
    const opensFromLink = entry === '案件連結';
    const row = timeline('CASE-STRICT', opensFromLink ? 'intake_validation' : 'matching_pool');
    clientMocks.getCoreStageTimelines.mockImplementation(async (params: OrderCoreStageProjectionQueryParams) => (
      params.case_no === 'CASE-STRICT'
        ? page([row])
        : page([row], params.stage)
    ));
    clientMocks.getOrderDetail.mockResolvedValue({
      ...detail('CASE-STRICT', '嚴格解碼客戶'),
      start_date: '1999-01-01',
    });
    clientMocks.getOrderTerms.mockRejectedValue(new Error('strict decode: invalid OrderTerms payload'));
    let resolveAssignment!: (value: ReturnType<typeof assignment>) => void;
    clientMocks.getAssignmentPlan.mockReturnValue(new Promise((resolve) => {
      resolveAssignment = resolve;
    }));

    if (opensFromLink) window.history.replaceState(null, '', '#order-workbench-v2?case=CASE-STRICT');
    render(<OrderWorkbenchV2Page />);
    if (!opensFromLink) {
      await screen.findByText('CASE-STRICT');
      fireEvent.click(cardFor('CASE-STRICT'));
    }

    const dialog = await screen.findByRole('region', { name: '案件 CASE-STRICT' });
    await within(dialog).findByText('嚴格解碼客戶');
    const caseContext = dialog.querySelector('.order-case-context');
    expect(caseContext).toHaveTextContent('約定服務開始日1999-01-01');
    expect(caseContext).toHaveTextContent('服務量20 日 · 每日 9 小時');
    fireEvent.click(within(dialog).getByRole('button', { name: /確認客戶與服務需求/ }));
    expect(await within(dialog).findByRole('region', { name: '正式補件入口' })).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: /確認客戶與服務需求/ })).toHaveAttribute('aria-current', 'page');
    expect(within(dialog).queryByRole('button', { name: '案件異動' })).not.toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: '訂單與服務資料' })).not.toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole('button', { name: '← 返回待辦看板' }));
    await waitFor(() => expect(screen.queryByRole('region', { name: '案件 CASE-STRICT' })).not.toBeInTheDocument());
    await act(async () => { resolveAssignment(assignment('CASE-STRICT', 66)); });
    expect(screen.queryByRole('region', { name: '案件 CASE-STRICT' })).not.toBeInTheDocument();
    window.history.replaceState(null, '', '/');
  });
});
