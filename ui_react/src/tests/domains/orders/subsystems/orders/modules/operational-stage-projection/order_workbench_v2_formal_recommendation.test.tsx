import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CandidateInformationDocument } from '../../../../../../../components/OrderInformationSheets';
import { OrderPreviewSections } from '../../../../../../../components/OrderCandidateInformationPanel';
import { OrderFormalRecommendationPanel } from '../../../../../../../components/OrderFormalRecommendationPanel';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import type { FormalPlanContactState } from '../../../../../../../api/scheduling/matching_plan_communication_client';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';
import { OrderWorkbenchV2Drawer } from '../../../../../../../components/OrderWorkbenchV2Drawer';
import { UnsavedChangesProvider, useUnsavedNavigation } from '../../../../../../../components/UnsavedChanges';
import { CORE_STAGE_CODES, SUBSTATUS_BY_STAGE_STATUS } from '../../../../../../../api/orders/order_core_stage_projection_schemas';
import { staffWebProfileClient } from '../../../../../../../api/staff/staff_web_profile_client';

const mocks = vi.hoisted(() => ({
  searchSegmentedCaregivers: vi.fn(), cancelRecommendation: vi.fn(), query: vi.fn(), searchInquiryCandidates: vi.fn(), createSingleCaregiverPlan: vi.fn(), queryMatchingPlanReceipt: vi.fn(), queryContactState: vi.fn(),
  recordCustomerDecision: vi.fn(), queryPlan: vi.fn(), getDetail: vi.fn(), getAssignmentPlan: vi.fn(),
  sendCustomerConfirmation: vi.fn(), previewCustomerConfirmation: vi.fn(), recordFormalPlanWillingness: vi.fn(),
  registryQuery: vi.fn(), registryPreview: vi.fn(), registryApply: vi.fn(),
  coreTimelines: vi.fn(), getTerms: vi.fn(), replacementQuery: vi.fn(), replacementPreview: vi.fn(), replacementApply: vi.fn(),
}));
vi.mock('../../../../../../../api/staff_directory/staff_directory_client', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../../../../api/staff_directory/staff_directory_client')>(),
  loadActiveStaffIds: vi.fn(async () => new Set([8892, 8893, 8894])),
}));
vi.mock('../../../../../../../api/orders/order_core_stage_projection_client', () => ({ orderCoreStageProjectionClient: { getCoreStageTimelines: mocks.coreTimelines } }));
vi.mock('../../../../../../../components/OrderServiceDatesPanel', () => ({ OrderServiceDatesPanel: () => <p>服務日期工作區</p> }));
vi.mock('../../../../../../../components/OrderAssignmentPlanPanel', () => ({ OrderAssignmentPlanPanel: () => <p>排班工作區</p> }));
vi.mock('../../../../../../../components/ContractExternalSigningActions', () => ({ ContractExternalSigningActions: () => <p>契約工作區</p> }));
vi.mock('../../../../../../../api/orders/service_before_replacement_client', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../../../../api/orders/service_before_replacement_client')>(),
  serviceBeforeReplacementClient: { query: mocks.replacementQuery, preview: mocks.replacementPreview, apply: mocks.replacementApply },
}));
vi.mock('../../../../../../../api/scheduling/candidate_contact_pool_client', () => ({ candidateContactPoolClient: { query: mocks.query } }));
vi.mock('../../../../../../../api/scheduling/matching_candidate_workflow_client', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../../../../api/scheduling/matching_candidate_workflow_client')>(), matchingCandidateWorkflowClient: {
  createSingleCaregiverPlan: mocks.createSingleCaregiverPlan, queryMatchingPlanReceipt: mocks.queryMatchingPlanReceipt,
  searchInquiryCandidates: mocks.searchInquiryCandidates, searchSegmentedCaregivers: mocks.searchSegmentedCaregivers,
} }));
vi.mock('../../../../../../../api/scheduling/matching_plan_communication_client', () => ({ matchingPlanCommunicationClient: {
  cancelRecommendation: mocks.cancelRecommendation, queryContactState: mocks.queryContactState, recordCustomerDecision: mocks.recordCustomerDecision,
  sendCustomerConfirmation: mocks.sendCustomerConfirmation, previewCustomerConfirmation: mocks.previewCustomerConfirmation,
  recordFormalPlanWillingness: mocks.recordFormalPlanWillingness,
} }));
vi.mock('../../../../../../../api/scheduling/waiting_deposit_lock_client', () => ({ waitingDepositLockClient: { queryPlan: mocks.queryPlan } }));
vi.mock('../../../../../../../api/orders/order_query_client', () => ({ ordersQueryClient: { getOrderDetail: mocks.getDetail, getAssignmentPlan: mocks.getAssignmentPlan, getOrderTerms: mocks.getTerms } }));
vi.mock('../../../../../../../api/client_registry/client_registry_client', () => ({ clientRegistryClient: {
  query: mocks.registryQuery, preview: mocks.registryPreview, apply: mocks.registryApply,
} }));

const CASE = '115000285';
const inquiryPeriod = (caseNo: string, start = '2026-09-01', end = '2026-09-05') => ({
  case_no: caseNo, planned_start_date: start, planned_end_date: end, conflicts: [], candidate_options: [],
});
const profilePreview = (staffId: number, staffName: string) => ({
  staff_id: staffId, staff_name: staffName, admin_preview_url: `/api/v1/admin/staff-web-profile/${staffId}/preview`,
});
function pool() {
  return { pool_id: 9, case_no: CASE, candidates: [
    { id: 17, staff_id: 8892, staff_name: '月嫂甲', status: 'active', willingness: 'willing' },
    { id: 18, staff_id: 8893, staff_name: '月嫂乙', status: 'active', willingness: 'unwilling' },
    { id: 19, staff_id: 8894, staff_name: '月嫂丙', status: 'withdrawn', willingness: 'willing' },
  ].map((candidate) => ({ ...candidate, service_start_date: '2026-09-01', service_end_date: '2026-09-05',
    created_at: '2026-09-03T00:00:00Z', reason: null, information: { '1': null, '2': null } })) };
}
function contactState(): FormalPlanContactState {
  return { plan: { id: 51, case_no: CASE, communication_version: 4, status: 'proposed', is_active: 1 },
    segments: [{ segment_id: 71, willingness: 'willing' }], all_willing: true,
    customer_decision: 'pending', customer_profiles_status: 'manually_confirmed', customer_profiles_manual_confirmation: null };
}
function plan(command?: { caseNo: string; actor: string; asOf: string; key: string; segments?: Array<{ staff_id: number; start_date: string; end_date: string }> }) {
  const segments = command?.segments ?? [{ staff_id: 8892, start_date: '2026-09-01', end_date: '2026-09-05' }];
  return { plan_id: 51, case_no: command?.caseNo ?? CASE, version: 1, status: 'proposed', result: 'created',
    actor: command?.actor ?? 'operator-1', as_of: command?.asOf ?? '2026-09-12', event_key: command?.key ?? 'formal-plan-test-key',
    command_fingerprint: 'a'.repeat(64), replayed: false,
    segments: segments.map((segment, index) => ({
      segment_order: index + 1, staff_id: segment.staff_id,
      assigned_start_date: segment.start_date, assigned_end_date: segment.end_date,
    })) };
}
let exists: boolean;
let contact: FormalPlanContactState;
let activeLockId: number | null;
let contractNoteValue: string;
let contractNoteVersion: number;
function registryDetail() {
  return {
    case_no: CASE,
    client: {
      client_id: 7,
      version: contractNoteVersion,
      values: { notes: contractNoteValue },
      field_capabilities: {
        notes: { owner: 'client_profile', editable: true, reason: null, options: null },
      },
    },
  };
}
function activePlan() {
  return { planId: contact.plan.id, status: contact.plan.status, activeLockId,
    planVersion: contact.prior_matching_confirmation ? 2 : 1,
    segments: contact.segments.map((segment, index) => ({ segmentId: segment.segment_id, sequence: index + 1,
      staffId: 8892 + index, assignedStartDate: '2026-09-01', assignedEndDate: '2026-09-05' })) };
}
async function openCandidatePicker() {
  await screen.findByRole('heading', { name: '選定推薦月嫂' });
}
async function loadCandidates() {
  await openCandidatePicker();
  await screen.findByText('未設定 月嫂甲');
}
async function prepareSending() {
  const send = await screen.findByRole('button', { name: '寄送確認資訊給客戶' });
  await waitFor(() => expect(send).toBeEnabled());
  const summary = screen.getByText('調整寄送訊息');
  if (!summary.closest('details')?.open) fireEvent.click(summary);
}
async function openManual() {
  if (!screen.queryByLabelText('方案 51 客戶決策依據')) fireEvent.click(await screen.findByRole('button', { name: '手動記錄客戶決定' }));
}

async function createFormalPlan() {
  await loadCandidates();
  const button = screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await screen.findByText('正式媒合方案已建立：#51');
}
async function openExisting(onObserved = vi.fn()) {
  exists = true;
  render(<OrderFormalRecommendationPanel caseNo={CASE} onObserved={onObserved} />);
  await screen.findByRole('heading', { name: /^推薦方案/ });
  return onObserved;
}

function ManualResponseNavigation() {
  const [opened, setOpened] = useState(true);
  const { requestLeave } = useUnsavedNavigation();
  return <>
    <button onClick={() => requestLeave(() => setOpened(false))}>前往其他頁面</button>
    <button onClick={() => setOpened(true)}>返回原案件</button>
    {opened ? <OrderFormalRecommendationPanel caseNo={CASE} /> : <h1>其他頁面</h1>}
  </>;
}

function pendingManualResponse() {
  const command = { kind: 'customer_decision' as const, caseNo: CASE, planId: 51, expectedVersion: 4,
    decision: 'accepted' as const, reason: '原電話確認內容', key: 'original-manual-key', actor: 'operator-1' };
  orderMutationFlowStore.setFormalManualResponse(CASE, { status: 'outcome_unknown', command, receipt: null, error: null });
  return command;
}

describe('待辦看板 Beta 正式方案建立與既有方案續辦', () => {
  afterEach(() => vi.useRealTimers());
  beforeEach(() => {
    vi.restoreAllMocks();
    Object.values(mocks).forEach((mock) => mock.mockReset());
    orderMutationFlowStore.clearAll();
    vi.spyOn(sessionClient, 'getUser').mockReturnValue({ username: 'operator-1' } as never);
    vi.spyOn(staffWebProfileClient, 'publishedProfile').mockResolvedValue({ name: '月嫂甲', groups: [] });
    exists = false; contact = contactState(); activeLockId = null;
    contractNoteValue = 'A'; contractNoteVersion = 0;
    mocks.registryQuery.mockImplementation(async () => registryDetail());
    mocks.registryPreview.mockImplementation(async (_caseNo, _owner, changes, expectedVersion) => ({
      owner: 'client_profile', aggregate_identity: CASE, current_version: expectedVersion,
      before: { notes: contractNoteValue }, after: { notes: changes.notes },
      preview_fingerprint: 'b'.repeat(64),
    }));
    mocks.registryApply.mockImplementation(async (_caseNo, _owner, changes, expectedVersion) => {
      contractNoteValue = changes.notes ?? '';
      contractNoteVersion = expectedVersion + 1;
      return {
        owner: 'client_profile', aggregate_identity: CASE,
        resulting_version: contractNoteVersion, changed_fields: ['notes'],
        preview_fingerprint: 'b'.repeat(64), idempotency_key: 'contract-note-test',
        replayed: false, readback: { notes: contractNoteValue },
      };
    });
    mocks.query.mockResolvedValue(pool());
    mocks.searchInquiryCandidates.mockImplementation(async (caseNo: string) => inquiryPeriod(caseNo));
    mocks.searchSegmentedCaregivers.mockImplementation(async (caseNo: string) => inquiryPeriod(caseNo));
    mocks.getDetail.mockResolvedValue({ case_no: CASE, order_status: '訂單成立' });
    mocks.getAssignmentPlan.mockResolvedValue({ service_started: false, assignments: [] });
    mocks.queryPlan.mockImplementation(async () => {
      if (!exists) throw new ApiHttpError(404, 'not_found', 'no active plan');
      return activePlan();
    });
    mocks.queryContactState.mockImplementation(async () => structuredClone(contact));
    mocks.previewCustomerConfirmation.mockImplementation(async (_caseNo, planId, expectedVersion) => ({
      case_no: CASE, plan_id: planId, expected_version: expectedVersion,
      order_information_1_ready: true, order_information_2_ready: true,
      weekly_service_ready: true, weekly_service_row_count: 1,
      estimated_installments: {
        deposit_amount_ntd: 13000, first_payment_amount_ntd: 45000,
        second_payment_amount_ntd: 3000, floor_fee_ntd: 1000,
        total_amount_ntd: 61000,
      },
      special_leave_reminders: ['2026-09-03 國定假日'],
      order_information_1: [{ segment_id: 71, staff_id: 8892, staff_name: '月嫂甲', text: '訂單資訊－1',
        line_sections: [{ title: '客戶付款約定', rows: [['客戶應付總額', 'NT$ 48,000']] }] }],
      order_information_2: [{ segment_id: 71, staff_id: 8892, staff_name: '月嫂甲', text: '訂單資訊－2',
        line_sections: [{ title: '飲食與照護需求', rows: [['飲食習慣', '清淡']] }] }],
      weekly_service_rows: [{ serial_number: 1, staff_name: '月嫂甲', week_start_date: '2026-09-01', week_end_date: '2026-09-07', service_hours_per_day: 8, weekly_work_days: 5, weekly_hours: 40, special_leave_text: '2026-09-03 國定假日' }],
      caregiver_web_profiles: [profilePreview(8892, '月嫂甲')],
      blockers: [], send_allowed: true,
    }));
    mocks.createSingleCaregiverPlan.mockImplementation(async (command) => { exists = true; return plan(command); });
    mocks.recordCustomerDecision.mockImplementation(async (_caseNo, _planId, _version, decision) => {
      contact = { ...contact, customer_decision: decision, plan: { ...contact.plan,
        communication_version: 5, status: decision === 'accepted' ? 'accepted' : 'proposed' } };
      return { event_id: 91, case_no: CASE, plan_id: 51, segment_id: null, event_key: 'test-decision-key', communication_version: 5, source: 'admin', willingness: null, customer_decision: decision };
    });
    mocks.recordFormalPlanWillingness.mockImplementation(async (caseNo, planId, segmentId, version, reason, eventKey, actor, willingness) => {
      const segments = contact.segments.map(segment => segment.segment_id === segmentId ? { ...segment, willingness } : segment);
      contact = { ...contact, segments, all_willing: segments.every(segment => segment.willingness === 'willing'),
        plan: { ...contact.plan, communication_version: version + 1 } };
      return { event_id: 92, case_no: caseNo, plan_id: planId, segment_id: segmentId, event_key: eventKey,
        communication_version: version + 1, source: 'admin', willingness, customer_decision: null, reason, actor };
    });
    mocks.sendCustomerConfirmation.mockImplementation(async (_caseNo, _planId, version) => {
      contact = { ...contact, customer_profiles_status: 'pending', plan: { ...contact.plan, communication_version: version + 1 } };
      return { intent_id: 81, line_delivery_task_id: null, delivery_status: 'pending', notification_kind: 'customer_profiles' };
    });
  });

  it('客戶接受寫入失敗顯示當前確認資訊警示，且既有操作不變', async () => {
    contact.customer_profiles_status = 'sent';
    contact.latest_customer_acceptance_failure = {
      occurred_at: '2026-12-29T01:00:00Z', reason: '客戶確認內容已變更',
    };
    await openExisting();
    const region = within(screen.getByRole('region', { name: '客戶確認資訊' }));
    expect(await region.findByRole('alert')).toHaveTextContent('客戶曾於 LINE 點選接受配對，但因『客戶確認內容已變更』未能自動寫入；請重新寄送確認資訊，或確認無誤後使用下方『手動記錄客戶決定』。');
    expect(await region.findByRole('button', { name: '重新寄送確認資訊給客戶' })).toBeInTheDocument();
    expect(region.getByRole('button', { name: '手動記錄客戶決定' })).toBeInTheDocument();
    expect(mocks.recordCustomerDecision).not.toHaveBeenCalled();
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });

  it('既有接受方案不顯示歷史客戶接受失敗警示', async () => {
    contact.customer_decision = 'accepted';
    contact.plan.status = 'accepted';
    contact.latest_customer_acceptance_failure = {
      occurred_at: '2026-12-29T01:00:00Z', reason: '客戶確認內容已變更',
    };
    await openExisting();
    const success = screen.getByRole('region', { name: '方案 51 等待訂金鎖' });
    expect(success).toHaveClass('formal-recommendation-success');
    expect(screen.queryByText(/客戶曾於 LINE 點選接受配對/)).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: '客戶確認資訊' })).not.toBeInTheDocument();
  });

  it.each([null, undefined])('客戶接受失敗欄位缺省或空值 %s 保持既有畫面與操作', async failure => {
    contact.latest_customer_acceptance_failure = failure;
    await openExisting();
    const region = within(screen.getByRole('region', { name: '客戶確認資訊' }));
    expect(region.queryByText(/客戶曾於 LINE 點選接受配對/)).not.toBeInTheDocument();
    expect(region.getByRole('button', { name: '手動記錄客戶決定' })).toBeInTheDocument();
  });

  it.each([['sent', '確認資訊已送達', 'delivered'], ['pending', '等待系統寄送', 'in-progress'], ['failed', '寄送失敗', 'failed']] as const)('確認資訊 %s 使用獨立狀態徽章並保留按鈕語意', async (status, label, variant) => {
    contact.customer_profiles_status = status;
    await openExisting();
    const info = screen.getByRole('region', { name: '客戶確認資訊' });
    const region = within(info);
    const badge = region.getByText(label, { exact: true });
    expect(badge).toHaveClass('formal-recommendation-status');
    expect(badge).toHaveAttribute('data-delivery-status', variant);
    const summary = await region.findByRole('region', { name: '預計分期與特殊休假提醒' });
    expect(summary).toHaveClass('formal-confirmation-summary-grid');
    expect(within(summary).getByText('合計：NT$ 61,000')).toBeInTheDocument();
    const view = region.getByRole('button', { name: '查看客戶確認資訊' });
    const actions = view.parentElement;
    expect(actions).toHaveClass('formal-confirmation-actions');
    expect(actions).toContainElement(region.getByRole('button', { name: '重新寄送確認資訊給客戶' }));
    expect(actions).toContainElement(region.getByRole('button', { name: '手動記錄客戶決定' }));
    expect(region.getByText('調整寄送訊息').closest('details')).toHaveClass('formal-recommendation-inline-details');
    expect(view).toHaveAttribute('aria-expanded', 'false');
  });

  it('重新讀到已延後的案件期間時，不以舊同意日期建立推薦方案', async () => {
    mocks.getDetail.mockResolvedValue({ case_no: CASE, order_status: '訂單成立',
      start_date: '2026-09-03', end_date: '2026-09-07' });
    const openCandidates = vi.fn();
    render(<OrderFormalRecommendationPanel caseNo={CASE} onOpenCandidates={openCandidates} />);
    await loadCandidates();
    mocks.searchInquiryCandidates.mockResolvedValue(inquiryPeriod(CASE, '2026-09-03', '2026-09-07'));
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('2026-09-01 ～ 2026-09-05');
    expect(alert).toHaveTextContent('2026-09-03 ～ 2026-09-07');
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
    expect(orderMutationFlowStore.getFormalPlanCreation(CASE, 'single')).toBeUndefined();
    fireEvent.click(screen.getByRole('button', { name: '返回尋找人選' }));
    expect(openCandidates).toHaveBeenCalledOnce();
  });

  it('舊期間仍在最新期間範圍內也不可推薦，更新並重新同意後才送出新期間', async () => {
    const planned = inquiryPeriod(CASE, '2026-09-01', '2026-09-07');
    mocks.searchInquiryCandidates.mockResolvedValue(planned);
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await loadCandidates();
    const create = () => screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' });
    expect(screen.getByText(/原期間（與案件最新期間不符/)).toBeVisible();
    expect(create()).toBeDisabled();
    fireEvent.click(create());
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();

    const withWillingness = (willingness: string) => {
      const original = pool();
      return { ...original, candidates: [{ ...original.candidates[0],
        service_start_date: planned.planned_start_date, service_end_date: planned.planned_end_date, willingness }] };
    };
    mocks.query.mockResolvedValue(withWillingness('pending'));
    fireEvent.click(screen.getByRole('button', { name: '更新人選' }));
    await screen.findByText(/目前沒有已願意承接/);
    expect(screen.queryByRole('button', { name: '以 月嫂甲 建立正式媒合方案' })).not.toBeInTheDocument();

    mocks.query.mockResolvedValue(withWillingness('willing'));
    fireEvent.click(screen.getByRole('button', { name: '更新人選' }));
    await loadCandidates();
    expect(create()).toBeEnabled();
    fireEvent.click(create());
    await waitFor(() => expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledWith(expect.objectContaining({
      segments: [{ staff_id: 8892, start_date: '2026-09-01', end_date: '2026-09-07' }],
    })));
  });

  it.each([
    ['2026-09-01', '2026-09-05'],
    ['2026-09-03', '2026-09-07'],
  ])('重排後已有實際服務日期，候選同意 %s ～ %s 均不可從推薦另開方案', async (start, end) => {
    const original = pool();
    mocks.query.mockResolvedValue({ ...original, candidates: original.candidates.map(candidate => ({
      ...candidate, service_start_date: start, service_end_date: end,
    })) });
    mocks.searchInquiryCandidates.mockResolvedValue(inquiryPeriod(CASE, start, end));
    mocks.getDetail.mockResolvedValue({
      case_no: CASE, order_status: '訂單成立',
      start_date: '2026-09-01', end_date: '2026-09-05',
      actual_start_date: '2026-09-03', actual_end_date: '2026-09-07',
    });
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await loadCandidates();
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('本案已有正式服務紀錄');
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
    expect(orderMutationFlowStore.getFormalPlanCreation(CASE, 'single')).toBeUndefined();
  });

  it.each([
    ['2027-01-05', null, '訂單成立', false, false, null],
    ['2027-01-05', null, '訂單成立', false, true, '本案已有正式指派'],
    ['2027-01-04', null, '訂單成立', false, false, '本案已有正式服務紀錄'],
    ['2027-01-03', null, '訂單成立', false, false, '本案已有正式服務紀錄'],
    ['2027-01-05', '2027-01-06', '訂單成立', false, false, '本案已有正式服務紀錄'],
    ['2027-01-05', null, '服務中', false, false, '本案已有正式服務紀錄'],
    ['2027-01-05', null, '訂單完成', false, false, '本案已有正式服務紀錄'],
    ['2027-01-05', null, '訂單成立', true, false, '本案已有正式服務紀錄'],
  ])('推薦建立重新讀回開始 %s／結束 %s／狀態 %s，依台北今日而非單純存在日期阻擋', async (start, end, status, started, assigned, blocker) => {
    // UTC 1/3 仍未跨日，但台北已是 1/4。
    vi.setSystemTime(new Date('2027-01-03T16:01:00Z'));
    mocks.getDetail.mockResolvedValue({ case_no: CASE, order_status: status, actual_start_date: start, actual_end_date: end });
    mocks.getAssignmentPlan.mockResolvedValue({ service_started: started, assignments: assigned ? [{ assignment_id: 301 }] : [] });
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await loadCandidates();
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    if (blocker) {
      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent(blocker);
      if (assigned && !started) expect(alert).not.toHaveTextContent('本案已有正式服務紀錄');
      expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
    } else {
      await screen.findByText('正式媒合方案已建立：#51');
      expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledWith(expect.objectContaining({ asOf: '2027-01-04' }));
    }
  });

  it.each([
    [false, '2027-01-05', null],
    [true, '2027-01-05', '本案已有正式指派'],
    [false, '2027-01-04', '本案已有正式服務紀錄'],
  ])('案件抽屜指派=%s、開始=%s，推薦入口顯示正確指引', async (assigned, start, blocker) => {
    vi.setSystemTime(new Date('2027-01-03T16:01:00Z'));
    mocks.getDetail.mockResolvedValue({ case_no: CASE, client_name: '合成測試客戶', order_status: '訂單成立',
      actual_start_date: start, actual_end_date: null, service_days: 5, service_hours_per_day: 8 });
    mocks.getTerms.mockResolvedValue({});
    mocks.getAssignmentPlan.mockResolvedValue({ case_no: CASE, service_started: false,
      assignments: assigned ? [{ assignment_id: 301, staff_id: 8892, sequence: 1,
        assigned_start_date: start, assigned_end_date: '2027-01-09', official_service_dates: [] }] : [] });
    mocks.coreTimelines.mockResolvedValue({ items: [{ case_no: CASE, branch_type: 'normal', lifecycle_status: '訂單成立',
      current_core_stage_code: 'formal_recommendation', current_core_stage_ordinal: CORE_STAGE_CODES.indexOf('formal_recommendation') + 1,
      core_stages: CORE_STAGE_CODES.map((code, index) => {
        const status = code === 'formal_recommendation' ? 'in_progress' : 'completed';
        return { ordinal: index + 1, code, label: code, status, substatus_code: SUBSTATUS_BY_STAGE_STATUS[code][status],
          source: { owner: 'Scheduling', identity: code, version: 5 }, blockers: [], warnings: [] };
      }) }] });
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    if (blocker) {
      expect(await screen.findByText(new RegExp(blocker))).toBeVisible();
      if (assigned) expect(screen.queryByText(/本案已有正式服務紀錄/)).not.toBeInTheDocument();
      expect(screen.queryByRole('heading', { name: '選定推薦月嫂' })).not.toBeInTheDocument();
    } else {
      await loadCandidates();
      expect(screen.queryByText(/本案已有正式服務紀錄/)).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' })).toBeEnabled();
    }
  });

  it('候選面板載入後已有正式指派時，重新讀取並拒絕建立推薦', async () => {
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await loadCandidates();
    mocks.getAssignmentPlan.mockResolvedValue({ service_started: false, assignments: [{ assignment_id: 1 }] });
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('本案已有正式指派');
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
  });

  it('已回讀正式班表的推薦面板顯示排班入口，不開候選清單', async () => {
    const openServiceDates = vi.fn();
    render(<OrderFormalRecommendationPanel caseNo={CASE} actualServiceRecorded onOpenServiceDates={openServiceDates} />);
    fireEvent.click(await screen.findByRole('button', { name: '前往服務日期與排班' }));
    expect(openServiceDates).toHaveBeenCalledOnce();
    expect(screen.queryByRole('heading', { name: '選定推薦月嫂' })).not.toBeInTheDocument();
    expect(mocks.query).not.toHaveBeenCalled();
  });

  it('依最新約定服務期間建立推薦時仍送出原同意日期', async () => {
    mocks.getDetail.mockResolvedValue({ case_no: CASE, order_status: '訂單成立',
      start_date: '2026-09-01', end_date: '2026-09-05' });
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await loadCandidates();
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    await waitFor(() => expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledWith(expect.objectContaining({
      segments: [{ staff_id: 8892, start_date: '2026-09-01', end_date: '2026-09-05' }],
    })));
  });

  it.each([409, 422])('建立方案明確拒絕 %s 時顯示原因並保留修正入口，不鎖成結果未明', async status => {
    mocks.createSingleCaregiverPlan.mockRejectedValue(new ApiHttpError(status, 'matching_candidate_no_longer_available', '候選月嫂或檔期已變更，請重新選擇。'));
    render(<OrderFormalRecommendationPanel caseNo={CASE} onOpenCandidates={vi.fn()} />);
    await loadCandidates();
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('候選月嫂或檔期已變更，請重新選擇。');
    expect(screen.getByRole('button', { name: '返回尋找人選' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: '確認建立結果' })).not.toBeInTheDocument();
    expect(orderMutationFlowStore.getFormalPlanCreation(CASE, 'single')).toBeUndefined();
  });

  it('原建立結果未明且收據查詢遭拒時，保留原操作並就地顯示原因', async () => {
    mocks.createSingleCaregiverPlan.mockRejectedValue(new Error('網路中斷，建立結果待核對。'));
    mocks.queryMatchingPlanReceipt.mockRejectedValue(new ApiHttpError(403, 'forbidden', '目前無權查詢原操作結果。'));
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await loadCandidates();
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    const confirm = await screen.findByRole('button', { name: '確認建立結果' });
    expect(screen.getByText('原因：網路中斷，建立結果待核對。')).toBeVisible();
    const original = orderMutationFlowStore.getFormalPlanCreation(CASE, 'single')!.command;
    fireEvent.click(confirm);
    expect(await screen.findByText('原因：目前無權查詢原操作結果。')).toBeVisible();
    expect(orderMutationFlowStore.getFormalPlanCreation(CASE, 'single')).toMatchObject({ status: 'outcome_unknown', command: original });
    expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledTimes(1);
  });

  it('確認原命令未保存後重試遭明確拒絕，解除鎖定並顯示修正原因', async () => {
    mocks.createSingleCaregiverPlan.mockRejectedValueOnce(new Error('網路中斷'))
      .mockRejectedValueOnce(new ApiHttpError(409, 'matching_candidate_no_longer_available', '檔期已變更，請返回尋找人選。'));
    mocks.queryMatchingPlanReceipt.mockRejectedValue(new ApiHttpError(404, 'not_found', '原命令未保存'));
    render(<OrderFormalRecommendationPanel caseNo={CASE} onOpenCandidates={vi.fn()} />);
    await loadCandidates();
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    fireEvent.click(await screen.findByRole('button', { name: '確認建立結果' }));
    expect(await screen.findByText('檔期已變更，請返回尋找人選。')).toBeVisible();
    expect(screen.getByRole('button', { name: '返回尋找人選' })).toBeEnabled();
    expect(orderMutationFlowStore.getFormalPlanCreation(CASE, 'single')).toBeUndefined();
    expect(mocks.createSingleCaregiverPlan.mock.calls[0][0]).toEqual(mocks.createSingleCaregiverPlan.mock.calls[1][0]);
  });

  it('不再顯示獨立的國定假日雙方協調入口', async () => {
    await openExisting();
    expect(screen.queryByText('國定假日上班雙方協調')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '檢查國定假日上班協議' })).not.toBeInTheDocument();
  });

  it('只让 active 且 willing 候選建立既有正式方案，並以 active-plan 與 contact-state 回讀', async () => {
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await loadCandidates();
    expect(screen.queryByText('月嫂乙')).not.toBeInTheDocument();
    expect(screen.queryByText('月嫂丙')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '以 月嫂乙 建立正式媒合方案' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '以 月嫂丙 建立正式媒合方案' })).not.toBeInTheDocument();
    const create = screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' });
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    await screen.findByText('正式媒合方案已建立：#51');
    expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledWith(expect.objectContaining({
      caseNo: CASE, actor: 'operator-1', segments: [{ staff_id: 8892, start_date: '2026-09-01', end_date: '2026-09-05' }],
      asOf: expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/), key: expect.stringMatching(/^orders-single-plan-/),
    }));
    expect(mocks.queryContactState).toHaveBeenCalledWith(CASE, 51);
    expect(screen.getAllByText('確認資訊已送達').length).toBeGreaterThan(0);
    expect(screen.queryByText('manually_confirmed')).not.toBeInTheDocument();
    expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledTimes(1);
  });

  it('正式方案回讀中只顯示讀取狀態，失敗後可重新讀取原方案', async () => {
    let rejectRead!: (reason: Error) => void;
    mocks.queryContactState.mockImplementationOnce(() => new Promise<FormalPlanContactState>((_resolve, reject) => {
      rejectRead = reject;
    }));
    const onObserved = vi.fn();
    render(<OrderFormalRecommendationPanel caseNo={CASE} onObserved={onObserved} />);
    await loadCandidates();
    const create = screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' });
    fireEvent.click(create);

    await waitFor(() => expect(mocks.queryContactState).toHaveBeenCalledWith(CASE, 51));
    expect(await screen.findByText('正在讀取推薦進度…')).toHaveAttribute('role', 'status');
    expect(screen.queryByText('方案已建立，請重新讀取最新狀態。')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^重新讀取$/ })).not.toBeInTheDocument();
    expect(create).toBeDisabled();
    expect(onObserved).not.toHaveBeenCalled();

    await act(async () => { rejectRead(new Error('聯繫狀態暫時無法讀取')); });
    expect(screen.getByText('方案已建立，請重新讀取最新狀態。')).toHaveAttribute('role', 'alert');
    expect(screen.getByText('原因：聯繫狀態暫時無法讀取')).toBeVisible();
    expect(screen.queryByText('正在讀取推薦進度…')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /^重新讀取$/ }));

    await screen.findByText('正式媒合方案已建立：#51');
    expect(screen.queryByRole('button', { name: /^重新讀取$/ })).not.toBeInTheDocument();
    expect(mocks.queryContactState).toHaveBeenCalledTimes(2);
    expect(mocks.queryContactState).toHaveBeenLastCalledWith(CASE, 51);
    expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledTimes(1);
    expect(onObserved).toHaveBeenCalledTimes(1);
  });

  it('回讀中離開畫面後返回，仍可重新讀取原方案並忽略舊查詢結果', async () => {
    let finishRead!: (data: FormalPlanContactState) => void;
    mocks.queryContactState.mockImplementationOnce(() => new Promise<FormalPlanContactState>(resolve => {
      finishRead = resolve;
    }));
    const firstView = render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await loadCandidates();
    fireEvent.click(screen.getByRole('button', { name: '以 月嫂甲 建立正式媒合方案' }));
    await waitFor(() => expect(mocks.queryContactState).toHaveBeenCalledWith(CASE, 51));
    firstView.unmount();

    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    fireEvent.click(await screen.findByRole('button', { name: /^重新讀取$/ }));
    await screen.findByText('正式媒合方案已建立：#51');
    await act(async () => { finishRead(structuredClone(contact)); });

    expect(orderMutationFlowStore.getFormalPlanCreation(CASE, 'single')).toBeUndefined();
    expect(screen.queryByRole('button', { name: /^重新讀取$/ })).not.toBeInTheDocument();
    expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledTimes(1);
  });

  it('將 Stage 5 current willing candidate 的 server dates 原樣交給正式方案 client', async () => {
    const candidate = {
      ...pool().candidates[0],
      service_start_date: '2026-12-01',
      service_end_date: '2026-12-20',
    };
    mocks.query.mockResolvedValue({ pool_id: 9, case_no: CASE, candidates: [candidate] });
    mocks.searchInquiryCandidates.mockResolvedValue(inquiryPeriod(CASE, '2026-12-01', '2026-12-20'));

    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await openCandidatePicker();
    const create = await screen.findByRole('button', { name: '以 月嫂甲 建立正式媒合方案' });
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);

    await waitFor(() => expect(mocks.createSingleCaregiverPlan).toHaveBeenCalledWith(expect.objectContaining({
      caseNo: CASE,
      segments: [{ staff_id: 8892, start_date: '2026-12-01', end_date: '2026-12-20' }],
    })));
  });

  it.each(['accepted', 'declined'] as const)('以目前 communication version 記錄客戶 %s，之後正式回讀及通知父頁', async (decision) => {
    const onObserved = vi.fn();
    render(<OrderFormalRecommendationPanel caseNo={CASE} onObserved={onObserved} />);
    await createFormalPlan();
    onObserved.mockClear();
    await openManual();
    fireEvent.change(screen.getByLabelText('方案 51 客戶決策依據'), { target: { value: '電話核對正式推薦。' } });
    fireEvent.click(screen.getByRole('button', { name: decision === 'accepted' ? '記錄方案 51 客戶接受' : '記錄方案 51 客戶拒絕' }));
    await waitFor(() => expect(screen.getAllByText(decision === 'accepted' ? '客戶已接受' : '客戶已拒絕').length).toBeGreaterThan(0));
    expect(mocks.recordCustomerDecision).toHaveBeenCalledWith(
      CASE, 51, 4, decision, '電話核對正式推薦。', expect.stringMatching(/^orders-formal-manual-customer-decision-51-/), 'operator-1',
    );
    expect(mocks.queryContactState).toHaveBeenCalledTimes(3);
    expect(onObserved).toHaveBeenCalledTimes(1);
    if (decision === 'declined') expect(screen.getByText('客戶未接受本次推薦')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '記錄方案 51 客戶接受' })).not.toBeInTheDocument();
  });

  it.each([401, 403, 409, 422])('原命令核對遇到一般 %s 時保留未知結果與真正原因，不把狀態當成未提交證明', async status => {
    const command = pendingManualResponse();
    mocks.recordCustomerDecision.mockRejectedValue(new ApiHttpError(status, 'HTTP_TEST', '當次查核遭拒'));
    await openExisting();
    fireEvent.click(screen.getByRole('button', { name: '以原操作重新確認正式人工回覆' }));
    await waitFor(() => expect(orderMutationFlowStore.getFormalManualResponse(CASE)).toMatchObject({
      status: 'outcome_unknown', command, error: expect.stringContaining('當次查核遭拒'),
    }));
    const state = orderMutationFlowStore.getFormalManualResponse(CASE)!;
    expect(state.error?.includes('恢復權限')).toBe(status === 401 || status === 403);
    expect(mocks.recordCustomerDecision).toHaveBeenCalledWith(CASE, 51, 4, 'accepted', command.reason, command.key, command.actor);
  });

  it('原 writer 明確確認未提交後解除操作保護並恢復原輸入', async () => {
    const command = pendingManualResponse();
    mocks.recordCustomerDecision.mockRejectedValue(new ApiHttpError(409, 'matching_manual_response_not_committed', '原方案版本已變更，本次未保存'));
    await openExisting();
    fireEvent.click(screen.getByRole('button', { name: '以原操作重新確認正式人工回覆' }));
    await screen.findByText('原方案版本已變更，本次未保存');
    expect(orderMutationFlowStore.getFormalManualResponse(CASE)).toBeUndefined();
    expect(screen.getByLabelText('方案 51 客戶決策依據')).toHaveValue(command.reason);
    expect(screen.getByRole('button', { name: '記錄方案 51 客戶接受' })).toBeEnabled();
  });

  it('顯示後端保存日期與原詢問的差異，不從週外框推算服務結束日', async () => {
    const preview = mocks.previewCustomerConfirmation.getMockImplementation()!;
    mocks.previewCustomerConfirmation.mockImplementation(async (...args) => ({
      ...await preview(...args), service_period_start: '2026-09-01', service_period_end: '2026-10-02',
    }));
    await openExisting();
    await screen.findByText(/已保存服務日期：2026-09-01 ～ 2026-10-02/);
    expect(screen.getByText(/與上方原詢問期間不同/)).toBeInTheDocument();
    expect(mocks.recordCustomerDecision).not.toHaveBeenCalled();
  });

  it('結果未知時可以站內離頁、保留原命令與原生警告，返回後仍以原鍵核對', async () => {
    exists = true;
    mocks.recordCustomerDecision.mockRejectedValueOnce(new Error('模擬連線中斷'));
    render(<UnsavedChangesProvider><ManualResponseNavigation /></UnsavedChangesProvider>);
    await screen.findByRole('heading', { name: /^推薦方案/ });
    await openManual();
    fireEvent.change(screen.getByLabelText('方案 51 客戶決策依據'), { target: { value: '已送出的原電話紀錄' } });
    fireEvent.click(screen.getByRole('button', { name: '記錄方案 51 客戶接受' }));
    await screen.findByRole('button', { name: '以原操作重新確認正式人工回覆' });
    const command = orderMutationFlowStore.getFormalManualResponse(CASE)!.command;
    fireEvent.click(screen.getByRole('button', { name: '前往其他頁面' }));
    await screen.findByRole('heading', { name: '其他頁面' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(orderMutationFlowStore.getFormalManualResponse(CASE)?.command).toEqual(command);
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '返回原案件' }));
    fireEvent.click(await screen.findByRole('button', { name: '以原操作重新確認正式人工回覆' }));
    await screen.findByText('客戶決定已完成正式回讀。');
    expect(mocks.recordCustomerDecision).toHaveBeenCalledTimes(2);
    expect(mocks.recordCustomerDecision.mock.calls[1]).toEqual(mocks.recordCustomerDecision.mock.calls[0]);
    expect(orderMutationFlowStore.getFormalManualResponse(CASE)).toBeUndefined();
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);
  });

  it('回讀失敗可離頁返回並只重新讀取，不能重新提交決定', async () => {
    exists = true;
    mocks.recordCustomerDecision.mockResolvedValue({ event_id: 91, communication_version: 5 });
    render(<UnsavedChangesProvider><ManualResponseNavigation /></UnsavedChangesProvider>);
    await screen.findByRole('heading', { name: /^推薦方案/ });
    await openManual();
    fireEvent.click(screen.getByRole('button', { name: '記錄方案 51 客戶接受' }));
    await screen.findByRole('button', { name: '只重新讀取正式人工回覆結果' });
    fireEvent.click(screen.getByRole('button', { name: '前往其他頁面' }));
    await screen.findByRole('heading', { name: '其他頁面' });
    expect(orderMutationFlowStore.getFormalManualResponse(CASE)?.receipt?.event_id).toBe(91);
    contact = { ...contact, customer_decision: 'accepted', plan: { ...contact.plan, communication_version: 5, status: 'accepted' } };
    fireEvent.click(screen.getByRole('button', { name: '返回原案件' }));
    fireEvent.click(await screen.findByRole('button', { name: '只重新讀取正式人工回覆結果' }));
    await screen.findByText('客戶決定已完成正式回讀。');
    expect(mocks.recordCustomerDecision).toHaveBeenCalledTimes(1);
  });

  it('切換登入身分後抵達的舊回條不能復活原案件或覆蓋新身分的操作', async () => {
    let finish!: (receipt: unknown) => void;
    mocks.recordCustomerDecision.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    exists = true;
    const view = render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await screen.findByRole('heading', { name: /^推薦方案/ });
    await openManual();
    fireEvent.click(screen.getByRole('button', { name: '記錄方案 51 客戶接受' }));
    await waitFor(() => expect(mocks.recordCustomerDecision).toHaveBeenCalledTimes(1));
    view.unmount();
    vi.spyOn(sessionClient, 'getUser').mockReturnValue({ username: 'operator-2' } as never);
    orderMutationFlowStore.clearAll();
    await act(async () => { finish({ event_id: 91, communication_version: 5 }); });
    expect(orderMutationFlowStore.getFormalManualResponse(CASE)).toBeUndefined();
  });

  it('舊身分的延遲回讀失敗不能改寫新身分的案件操作', async () => {
    const command = pendingManualResponse();
    orderMutationFlowStore.setFormalManualResponse(CASE, { status: 'observation_failed', command,
      receipt: { event_id: 91, communication_version: 5 } as never, error: null });
    exists = true;
    const view = render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await screen.findByRole('heading', { name: /^推薦方案/ });
    let rejectRead!: (reason: unknown) => void;
    mocks.queryContactState.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectRead = reject; }));
    fireEvent.click(screen.getByRole('button', { name: '只重新讀取正式人工回覆結果' }));
    await waitFor(() => expect(mocks.queryContactState).toHaveBeenCalledTimes(2));
    view.unmount();
    vi.spyOn(sessionClient, 'getUser').mockReturnValue({ username: 'operator-2' } as never);
    orderMutationFlowStore.clearAll();
    const replacement = { status: 'outcome_unknown' as const, command: { ...command, actor: 'operator-2', key: 'new-actor-command' }, receipt: null, error: null };
    orderMutationFlowStore.setFormalManualResponse(CASE, replacement);
    await act(async () => { rejectRead(new Error('舊查詢延遲失敗')); });
    expect(orderMutationFlowStore.getFormalManualResponse(CASE)).toBe(replacement);
  });

  it('電話已談妥時不要求先寄送客戶確認資訊，仍可用既有人工入口記錄接受', async () => {
    contact.customer_profiles_status = null;
    await openExisting();

    await openManual();
    fireEvent.change(screen.getByLabelText('方案 51 客戶決策依據'), {
      target: { value: '電話已確認客戶接受此人選。' },
    });
    fireEvent.click(screen.getByRole('button', { name: '記錄方案 51 客戶接受' }));

    await waitFor(() => expect(screen.getAllByText('客戶已接受').length).toBeGreaterThan(0));
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
    expect(mocks.recordCustomerDecision).toHaveBeenCalledWith(
      CASE, 51, 4, 'accepted', '電話已確認客戶接受此人選。',
      expect.stringMatching(/^orders-formal-manual-customer-decision-51-/), 'operator-1',
    );
  });

  it('沒有既有方案且候選 query 不可用時，不建立方案或記錄決策', async () => {
    mocks.query.mockRejectedValue(new Error('candidate pool unavailable'));
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await openCandidatePicker();
    await screen.findByText('candidate pool unavailable');
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
    expect(mocks.queryContactState).not.toHaveBeenCalled();
    expect(mocks.recordCustomerDecision).not.toHaveBeenCalled();
  });

  it('重新開頁直接續辦既有方案並發送確認資訊，不建立替代方案或冒充 LINE 送達', async () => {
    contact.customer_profiles_status = null;
    const onObserved = await openExisting();
    await screen.findByRole('button', { name: '寄送確認資訊給客戶' });
    await prepareSending();
    fireEvent.change(screen.getByLabelText('方案 51 確認資訊備註'), { target: { value: '請核對完整確認資訊。' } });
    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await screen.findByText('確認資訊發送工作已建立：#81（狀態：等待系統寄送）；尚不代表 LINE 已送達。');
    expect(mocks.sendCustomerConfirmation).toHaveBeenCalledWith(
      CASE, 51, 4, '請核對完整確認資訊。', expect.stringMatching(/^orders-customer-confirmation-51-/),
    );
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
    expect(onObserved).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('button', { name: '寄送確認資訊給客戶' })).not.toBeInTheDocument();
  });

  it('空白寄送備註在收合標題與按鈕旁清楚標示必填，填妥後可寄送', async () => {
    contact.customer_profiles_status = null;
    await openExisting();
    await prepareSending();
    const region = within(screen.getByRole('region', { name: '客戶確認資訊' }));
    const send = region.getByRole('button', { name: '寄送確認資訊給客戶' });
    const note = region.getByLabelText('方案 51 確認資訊備註');
    expect(region.getByText('可寄送')).toBeVisible();
    fireEvent.change(note, { target: { value: '  ' } });
    expect(send).toBeDisabled();
    expect(region.getByText('待填備註')).toBeVisible();
    expect(region.getByText('必填').closest('summary')).toHaveTextContent('調整寄送訊息');
    expect(region.getByText('請先填寫備註')).toBeVisible();
    expect(region.queryByRole('button', { name: /展開並填寫備註/ })).not.toBeInTheDocument();
    fireEvent.click(send);
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
    fireEvent.change(note, { target: { value: '已核對確認資訊' } });
    expect(send).toBeEnabled();
    expect(region.getByText('可寄送')).toBeVisible();
    expect(region.queryByText('必填')).not.toBeInTheDocument();
    expect(region.queryByText('請先填寫備註')).not.toBeInTheDocument();
  });

  it('第五步可保存並清除 F41 契約備註，且預覽顯示分期與特殊休假提醒', async () => {
    await openExisting();
    const note = await screen.findByLabelText('契約備註');
    await waitFor(() => expect(note).toHaveValue('A'));

    const previewCallsBeforeSave = mocks.previewCustomerConfirmation.mock.calls.length;
    fireEvent.change(note, { target: { value: 'B' } });
    fireEvent.click(screen.getByRole('button', { name: '保存契約備註' }));
    await screen.findByText('契約備註已保存並重新載入。');
    expect(note).toHaveValue('B');
    await waitFor(() => expect(mocks.previewCustomerConfirmation.mock.calls.length).toBeGreaterThan(previewCallsBeforeSave));
    expect(mocks.registryPreview).toHaveBeenCalledWith(CASE, 'profile', { notes: 'B' }, 0);
    expect(mocks.registryApply).toHaveBeenCalledWith(
      CASE, 'profile', { notes: 'B' }, 0, 'b'.repeat(64), '第五步契約備註',
    );

    const previewCallsBeforeClear = mocks.previewCustomerConfirmation.mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: '清除契約備註' }));
    await screen.findByText('契約備註已清除並重新載入。');
    expect(note).toHaveValue('');
    await waitFor(() => expect(mocks.previewCustomerConfirmation.mock.calls.length).toBeGreaterThan(previewCallsBeforeClear));
    expect(mocks.registryPreview).toHaveBeenLastCalledWith(CASE, 'profile', { notes: '' }, 1);
    expect(mocks.registryApply).toHaveBeenLastCalledWith(
      CASE, 'profile', { notes: '' }, 1, 'b'.repeat(64), '第五步契約備註',
    );

    expect(await screen.findByText('訂金：NT$ 13,000（含樓層費 NT$ 1,000）')).toBeInTheDocument();
    expect(screen.getByText('第一期：NT$ 45,000')).toBeInTheDocument();
    expect(screen.getByText('第二期：NT$ 3,000')).toBeInTheDocument();
    expect(screen.getByText('2026-09-03 國定假日')).toBeInTheDocument();
  });

  it('既有方案不重複載入候選池，仍可查看推薦及記錄客戶決定', async () => {
    mocks.query.mockRejectedValue(new Error('candidate pool unavailable'));
    await openExisting();
    expect(mocks.query).not.toHaveBeenCalled();
    await openManual();
    expect(screen.getByRole('button', { name: '記錄方案 51 客戶接受' })).toBeInTheDocument();
  });

  it.each(['accepted', 'locked'] as const)('既有 %s 方案不可重新建立或發送確認資訊', async (state) => {
    if (state === 'accepted') { contact.customer_decision = 'accepted'; contact.plan.status = 'accepted'; }
    else activeLockId = 88;
    await openExisting();
    expect(screen.queryByRole('button', { name: '以 月嫂甲 建立正式媒合方案' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '更換月嫂' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '寄送確認資訊給客戶' })).not.toBeInTheDocument();
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
  });

  it.each([null, 88])('已接受推薦以自動保留狀態取代手動上鎖，lock=%s', async lockId => {
    contact.customer_decision = 'accepted';
    activeLockId = lockId;
    await openExisting();
    expect(await screen.findByText(lockId === null ? '等待服務日期確認' : '推薦已確認・檔期已自動保留')).toBeVisible();
    expect(screen.queryByRole('button', { name: '確認保留檔期' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '檢查檔期' })).not.toBeInTheDocument();
  });

  it('active-plan 403 不當成沒有方案，不容許新建', async () => {
    mocks.queryPlan.mockRejectedValue(new ApiHttpError(403, 'forbidden', '無讀取權限'));
    render(<OrderFormalRecommendationPanel caseNo={CASE} />);
    await screen.findByText('目前無法讀取推薦進度');
    expect(screen.getByText('無讀取權限')).toBeInTheDocument();
    expect(screen.queryByText('選擇推薦月嫂')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '以 月嫂甲 建立正式媒合方案' })).not.toBeInTheDocument();
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
  });

  it('送出前版本已變更時停止，不用新版本偷換使用者已確認的方案', async () => {
    contact.customer_profiles_status = null;
    await openExisting();
    await prepareSending();
    fireEvent.change(screen.getByLabelText('方案 51 確認資訊備註'), { target: { value: '核對履歷' } });
    contact.plan.communication_version = 6;
    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await screen.findByText('正式方案版本已變更，請重新讀取後確認。');
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });

  it('active plan 在送出前換案時停止，不對其他方案發送', async () => {
    contact.customer_profiles_status = null;
    await openExisting();
    mocks.queryPlan.mockResolvedValue({ ...activePlan(), planId: 52 });
    await prepareSending();
    fireEvent.change(screen.getByLabelText('方案 51 確認資訊備註'), { target: { value: '核對履歷' } });
    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await screen.findByText('目前有效方案已變更，請重新載入；不對其他方案執行操作。');
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });

  it('receipt 回來但 owner 未觀察到發送時不報成功或通知父頁，也不重送', async () => {
    contact.customer_profiles_status = null;
    mocks.sendCustomerConfirmation.mockResolvedValue({ intent_id: 81, delivery_status: 'pending' });
    const onObserved = await openExisting();
    await prepareSending();
    fireEvent.change(screen.getByLabelText('方案 51 確認資訊備註'), { target: { value: '核對履歷' } });
    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await screen.findByText('操作後正式方案回讀尚未確認預期結果，請重新讀取；不重送操作。');
    expect(onObserved).not.toHaveBeenCalled();
    expect(mocks.sendCustomerConfirmation).toHaveBeenCalledTimes(1);
  });

  it('寄送結果不確定後由人員重試時沿用同一操作識別', async () => {
    contact.customer_profiles_status = null;
    mocks.sendCustomerConfirmation.mockRejectedValueOnce(new Error('連線中斷，結果尚未確認。'));
    await openExisting();
    await screen.findByRole('button', { name: '寄送確認資訊給客戶' });
    await prepareSending();
    fireEvent.change(screen.getByLabelText('方案 51 確認資訊備註'), { target: { value: '核對完整確認資訊' } });

    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await screen.findByText('連線中斷，結果尚未確認。');
    fireEvent.click(screen.getByRole('button', { name: '再試一次' }));
    await screen.findByRole('button', { name: '寄送確認資訊給客戶' });
    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await screen.findByText('確認資訊發送工作已建立：#81（狀態：等待系統寄送）；尚不代表 LINE 已送達。');

    expect(mocks.sendCustomerConfirmation).toHaveBeenCalledTimes(2);
    expect(mocks.sendCustomerConfirmation.mock.calls[1][4]).toBe(
      mocks.sendCustomerConfirmation.mock.calls[0][4],
    );
  });

  it('已寄送後可人工寄新版並使用不同操作識別', async () => {
    contact.customer_profiles_status = null;
    await openExisting();
    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    const resend = await screen.findByRole('button', { name: '重新寄送確認資訊給客戶' });
    await waitFor(() => expect(resend).toBeEnabled());
    fireEvent.click(resend);
    await waitFor(() => expect(mocks.sendCustomerConfirmation).toHaveBeenCalledTimes(2));
    expect(mocks.sendCustomerConfirmation.mock.calls[1][4]).not.toBe(mocks.sendCustomerConfirmation.mock.calls[0][4]);
  });

  it('多段已同意人選不要求再次正式同意，未同意者須記錄本次方案的意願而不冒充同意', async () => {
    contact = { ...contact, all_willing: false, segments: [{ segment_id: 71, willingness: 'willing' }, { segment_id: 72, willingness: 'pending' }] };
    await openExisting();
    expect(screen.getByText('仍有月嫂尚未同意本次服務')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /確認月嫂.*願意承接/ })).not.toBeInTheDocument();
    expect(mocks.recordFormalPlanWillingness).not.toHaveBeenCalled();
  });
  it.each([false, true])('正式推薦尚待意願時留在本頁記錄當前方案（已對齊日期：%s）', async aligned => {
    const planId = aligned ? 52 : 51;
    const segmentId = aligned ? 73 : 71;
    const version = aligned ? 1 : 4;
    contact = {
      ...contact, plan: { ...contact.plan, id: planId, communication_version: version },
      all_willing: false, customer_profiles_status: null,
      segments: [{ segment_id: segmentId, willingness: 'pending' }],
      prior_matching_confirmation: aligned ? {
        prior_plan_id: 51, prior_segment_id: 71,
        prior_caregiver_willingness: 'willing', prior_customer_decision: 'accepted',
      } : null,
    };
    exists = true;
    const openCandidates = vi.fn();
    render(<OrderFormalRecommendationPanel caseNo={CASE} onOpenCandidates={openCandidates} />);
    await screen.findByText('仍有月嫂尚未同意本次服務');
    if (aligned) expect(screen.getByText('原方案已同意，待確認新日期')).toBeInTheDocument();
    expect(screen.getByText('請點擊上方該月嫂右側的「手動修改月嫂意願」記錄本次方案的接案同意，或更換推薦人選。')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '前往詢問人選' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '寄送確認資訊給客戶' })).not.toBeInTheDocument();
    expect(mocks.recordFormalPlanWillingness).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '手動修改月嫂意願' }));
    fireEvent.click(screen.getByRole('radio', { name: '願意承接' }));
    fireEvent.click(screen.getByRole('button', { name: '儲存意願變更' }));

    await screen.findByText('月嫂意願變更已儲存並完成回讀。');
    expect(mocks.recordFormalPlanWillingness).toHaveBeenCalledExactlyOnceWith(
      CASE, planId, segmentId, version, '',
      expect.stringMatching(new RegExp(`^orders-formal-manual-willingness-${planId}-${segmentId}-`)), 'operator-1', 'willing',
    );
    expect(screen.queryByText('仍有月嫂尚未同意本次服務')).not.toBeInTheDocument();
    expect(screen.getByText('已同意承接')).toBeInTheDocument();
    expect(openCandidates).not.toHaveBeenCalled();
    await waitFor(() => expect(mocks.previewCustomerConfirmation).toHaveBeenCalledWith(CASE, planId, version + 1, expect.anything()));
  });

  it('通知不承接後要求換人，不用舊客戶接受繼續保留檔期', async () => {
    contact = { ...contact, all_willing: false, customer_decision: 'accepted', segments: [{ segment_id: 71, willingness: 'unwilling' }] };
    await openExisting();
    expect(screen.getByText('推薦月嫂已通知不承接')).toBeInTheDocument();
    expect(screen.queryByText('仍有月嫂尚未同意本次服務')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /預覽方案.*等待訂金鎖/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '更換月嫂' })).toBeEnabled();
  });

  it.each(['unwilling', 'pending'] as const)('正式方案 %s 改為願意並回讀後，可用新版本寄送客戶 LINE 確認資訊', async (prior) => {
    contact = { ...contact, all_willing: false, customer_profiles_status: null,
      segments: [{ segment_id: 71, willingness: 'willing' }, { segment_id: 72, willingness: prior }] };
    await openExisting();
    expect(screen.queryByRole('button', { name: '寄送確認資訊給客戶' })).not.toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('button', { name: '手動修改月嫂意願' })[1]!);
    const save = screen.getByRole('button', { name: '儲存意願變更' });
    window.alert = vi.fn();
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(screen.getByRole('radio', { name: '願意承接' })).toHaveFocus();
    expect(mocks.recordFormalPlanWillingness).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('radio', { name: '願意承接' }));
    expect(screen.getByLabelText('修改原因（選填）')).not.toBeRequired();
    const reason = prior === 'unwilling' ? '' : '電話確認月嫂改為願意承接本段服務。';
    fireEvent.change(screen.getByLabelText('修改原因（選填）'), { target: { value: reason } });
    fireEvent.click(save);
    await screen.findByText('月嫂意願變更已儲存並完成回讀。');
    expect(mocks.recordFormalPlanWillingness).toHaveBeenCalledWith(
      CASE, 51, 72, 4, reason,
      expect.stringMatching(/^orders-formal-manual-willingness-51-72-/), 'operator-1', 'willing',
    );
    expect(mocks.previewCustomerConfirmation).toHaveBeenCalledWith(CASE, 51, 5, expect.anything());
    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await screen.findByText('確認資訊發送工作已建立：#81（狀態：等待系統寄送）；尚不代表 LINE 已送達。');
    expect(mocks.sendCustomerConfirmation).toHaveBeenCalledWith(
      CASE, 51, 5, '請查收正式推薦月嫂的完整確認資訊。', expect.stringMatching(/^orders-customer-confirmation-51-/),
    );
    expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
  });

  it('仍可把正式願意改成不承接，並阻擋客戶確認資訊寄送', async () => {
    contact.customer_profiles_status = null;
    await openExisting();
    fireEvent.click(screen.getByRole('button', { name: '手動修改月嫂意願' }));
    fireEvent.change(screen.getByLabelText('修改原因（選填）'), { target: { value: '月嫂來電通知無法承接。' } });
    window.alert = vi.fn();
    const save = screen.getByRole('button', { name: '儲存意願變更' });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(window.alert).toHaveBeenCalled();
    expect(screen.getByRole('radio', { name: '願意承接' })).toHaveFocus();
    expect(mocks.recordFormalPlanWillingness).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('radio', { name: '不承接' }));
    fireEvent.click(screen.getByRole('button', { name: '儲存意願變更' }));
    await screen.findByText('月嫂意願變更已儲存並完成回讀。');
    expect(mocks.recordFormalPlanWillingness).toHaveBeenCalledWith(
      CASE, 51, 71, 4, '月嫂來電通知無法承接。', expect.any(String), 'operator-1', 'unwilling',
    );
    expect(screen.queryByRole('button', { name: '寄送確認資訊給客戶' })).not.toBeInTheDocument();
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });

  it('願意更正收到回條但正式回讀未確認時，保留操作並阻擋寄送直到重新回讀成功', async () => {
    contact = { ...contact, all_willing: false, customer_profiles_status: null, segments: [{ segment_id: 71, willingness: 'unwilling' }] };
    mocks.recordFormalPlanWillingness.mockResolvedValue({ event_id: 92, communication_version: 5 });
    await openExisting();
    fireEvent.click(screen.getByRole('button', { name: '手動修改月嫂意願' }));
    fireEvent.click(screen.getByRole('radio', { name: '願意承接' }));
    fireEvent.change(screen.getByLabelText('修改原因（選填）'), { target: { value: '月嫂確認可承接。' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存意願變更' }));
    await screen.findAllByText('正式人工回覆已收到收據，但目前方案回讀尚未確認相同版本與結果；只能重新讀取。');
    expect(screen.queryByRole('button', { name: '寄送確認資訊給客戶' })).not.toBeInTheDocument();
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
    contact = { ...contact, all_willing: true, segments: [{ segment_id: 71, willingness: 'willing' }],
      plan: { ...contact.plan, communication_version: 5 } };
    fireEvent.click(screen.getByRole('button', { name: '只重新讀取正式人工回覆結果' }));
    await screen.findByText('月嫂意願變更已儲存並完成回讀。');
    await waitFor(() => expect(screen.getByRole('button', { name: '寄送確認資訊給客戶' })).toBeEnabled());
    expect(mocks.recordFormalPlanWillingness).toHaveBeenCalledTimes(1);
  });

  it.each([
    { service_started: false, assignments: [{ assignment_id: 1 }] },
    { service_started: true, assignments: [] },
  ])('已有指派或服務事實時，不以意願更正旁路人員異動：%j', async (assignment) => {
    contact = { ...contact, all_willing: false, customer_profiles_status: null, segments: [{ segment_id: 71, willingness: 'unwilling' }] };
    mocks.getAssignmentPlan.mockResolvedValue(assignment);
    await openExisting();
    fireEvent.click(screen.getByRole('button', { name: '手動修改月嫂意願' }));
    fireEvent.click(screen.getByRole('radio', { name: '願意承接' }));
    fireEvent.change(screen.getByLabelText('修改原因（選填）'), { target: { value: '月嫂確認可承接。' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存意願變更' }));
    await screen.findByText('本案已有正式指派，請由換人或請假代班記錄人員異動。');
    expect(mocks.recordFormalPlanWillingness).not.toHaveBeenCalled();
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });


  it('撤銷既有單月嫂推薦後即回到單人與多月嫂配置入口', async () => {
    exists = true;
    mocks.getAssignmentPlan.mockResolvedValue({ case_no: CASE, service_started: false, assignments: [] });
    mocks.getTerms.mockResolvedValue({ case_no: CASE, scheduling_generation: 1, matching_plan_sync: { expected_service_dates: ['2026-09-01', '2026-09-05'] } });
    mocks.cancelRecommendation.mockImplementation(async () => { exists = false; return { event_id: 19, status: 'cancelled' }; });
    const observed = vi.fn();
    render(<OrderFormalRecommendationPanel caseNo={CASE} includeMultiCaregiver onObserved={observed} />);
    await screen.findByRole('heading', { name: '推薦方案' });
    fireEvent.click(screen.getByRole('button', { name: '更換月嫂' }));
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    expect(await screen.findByText('多月嫂接續方案')).toBeInTheDocument();
    expect(await screen.findByRole('heading', { name: '選定推薦月嫂' })).toBeInTheDocument();
    expect(mocks.cancelRecommendation).toHaveBeenCalledTimes(1);
    expect(observed).toHaveBeenCalledTimes(1);
  });

  it.each(['none', 'network', 'old-active'] as const)('LINE 拒接回讀使看板退回，R-04 後選新人並重新取得客戶接受（交接回讀：%s）', async (readbackCase) => {
    let phase: 'accepted' | 'withdrawn' | 'replacement' | 'new_proposed' | 'new_accepted' = 'accepted';
    let newPlan = false;
    let pendingReadbackFailure = false;
    contact = { ...contactState(), customer_decision: 'accepted', plan: { ...contactState().plan, status: 'accepted' } };
    const originalAcceptance = structuredClone(contact);
    const oldAssignment = { assignment_id: 301, staff_id: 8892, sequence: 1, assigned_start_date: '2026-09-01', assigned_end_date: '2026-09-05', official_service_dates: [] };
    mocks.getAssignmentPlan.mockImplementation(async () => ({ case_no: CASE, service_started: false,
      assignments: ['accepted', 'withdrawn'].includes(phase) ? [oldAssignment] : [] }));
    mocks.getTerms.mockResolvedValue({});
    mocks.getDetail.mockResolvedValue({ case_no: CASE, client_name: '合成測試客戶', order_status: '訂單成立', service_days: 5, service_hours_per_day: 8 });
    mocks.query.mockImplementation(async () => ({ ...pool(), candidates: pool().candidates.map(candidate => ({ ...candidate,
      status: candidate.id === 17 && newPlan === false && !['accepted', 'withdrawn'].includes(phase) ? 'withdrawn' : candidate.status,
      willingness: candidate.id === 18 ? 'willing' : candidate.willingness })) }));
    mocks.queryPlan.mockImplementation(async () => {
      if (phase === 'replacement' && pendingReadbackFailure) {
        pendingReadbackFailure = false;
        if (readbackCase === 'old-active') return activePlan();
        throw new Error('換人後回讀暫時失敗');
      }
      if (phase === 'replacement') throw new ApiHttpError(404, 'not_found', '原推薦已退役');
      return newPlan ? { planId: 52, status: 'proposed', activeLockId: null, planVersion: 1,
        segments: [{ segmentId: 72, sequence: 1, staffId: 8893, assignedStartDate: '2026-09-01', assignedEndDate: '2026-09-05' }] } : activePlan();
    });
    mocks.coreTimelines.mockImplementation(async () => {
      const code = phase === 'accepted' ? 'formal_service' : phase === 'replacement' ? 'matching_pool'
        : phase === 'new_accepted' ? 'external_signing_dispatch' : 'formal_recommendation';
      return { items: [{ case_no: CASE, branch_type: 'normal', lifecycle_status: '訂單成立',
        current_core_stage_code: code, current_core_stage_ordinal: CORE_STAGE_CODES.indexOf(code) + 1,
        core_stages: CORE_STAGE_CODES.map((item, index) => {
          const status = item === code ? phase === 'withdrawn' ? 'blocked' : 'in_progress' : 'completed';
          return { ordinal: index + 1, code: item, label: item === 'formal_recommendation' ? '推薦月嫂給客戶確認' : item,
            status, substatus_code: SUBSTATUS_BY_STAGE_STATUS[item][status], source: { owner: 'Scheduling', identity: item, version: 5 },
            blockers: item === code && phase === 'withdrawn' ? [{ code: 'recommendation_caregiver_unwilling', message: '推薦月嫂已通知不承接，請更換月嫂並重新取得客戶確認。' }] : [], warnings: [] };
        }) }] };
    });
    const ready = { case_no: CASE, scenario: 'R-04', outcome: 'ready', actual_service_day_count: 0, actual_service_dates: [],
      actual_service_proof: { case_no: CASE, service_dates: [], source_identity: 'official:301', source_version: 1, fingerprint: 'a'.repeat(64) },
      prior_generation_identity: 'generation:1', prior_event_identity: 'event:1', prior_aggregate_identity: 'aggregate:1',
      generation_version: 1, event_version: 1, aggregate_version: 1, impacted_roots: [], retained_roots: [],
      root_delta: { retained: [], superseded: [], created: [] }, candidate_pool_reuse_proof: null, successor_round: null,
      resume_step: 'step_2', blockers: [] };
    mocks.replacementQuery.mockResolvedValue(ready);
    mocks.replacementPreview.mockImplementation(async (_case, request) => ({ ...ready, reason: request.reason, evidence: [],
      expected_generation_version: 1, expected_event_version: 1, expected_aggregate_version: 1, preview_fingerprint: 'a'.repeat(64) }));
    mocks.replacementApply.mockImplementation(async () => {
      phase = 'replacement';
      pendingReadbackFailure = readbackCase !== 'none';
      return { status: 'applied', receipt: { case_no: CASE, replacement_generation_identity: 'generation:2' },
        readback: { case_no: CASE, generation_identity: 'generation:2', resume_step: 'step_2', candidate_count: 0, complete: true } };
    });
    mocks.createSingleCaregiverPlan.mockImplementation(async command => {
      expect(phase).toBe('replacement');
      expect(command.segments[0].staff_id).toBe(8893);
      newPlan = true; phase = 'new_proposed';
      contact = { ...contactState(), plan: { ...contactState().plan, id: 52, communication_version: 0 },
        segments: [{ segment_id: 72, staff_id: 8893, staff_name: '月嫂乙', willingness: 'willing' }],
        customer_decision: 'pending', customer_profiles_status: null };
      return { ...plan(command), plan_id: 52 };
    });
    const originalPreview = mocks.previewCustomerConfirmation.getMockImplementation()!;
    mocks.previewCustomerConfirmation.mockImplementation(async (...args) => ({ ...await originalPreview(...args), plan_id: contact.plan.id }));
    mocks.recordCustomerDecision.mockImplementation(async (caseNo, planId, version, decision, reason, eventKey) => {
      expect(planId).toBe(52); expect(contact.customer_decision).toBe('pending');
      contact = { ...contact, customer_decision: decision, plan: { ...contact.plan, communication_version: version + 1 } };
      phase = 'new_accepted';
      return { event_id: 101, case_no: caseNo, plan_id: planId, communication_version: version + 1,
        segment_id: null, event_key: eventKey, source: 'admin', willingness: null, customer_decision: decision, reason };
    });
    const view = render(<OrderWorkbenchV2Drawer key="before-line" caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    expect(await screen.findByText('排班工作區')).toBeVisible();
    // The separate owner integration test exercises the real LINE callback; this is its fresh API readback.
    contact = { ...contact, all_willing: false, segments: [{ segment_id: 71, staff_id: 8892, staff_name: '月嫂甲', willingness: 'unwilling' }],
      plan: { ...contact.plan, communication_version: 5 } };
    phase = 'withdrawn';
    view.rerender(<OrderWorkbenchV2Drawer key="after-line" caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    expect(await screen.findByText('推薦月嫂已通知不承接')).toBeVisible();
    expect(screen.getByRole('button', { name: /推薦月嫂給客戶確認.*需要處理/ })).toHaveAttribute('aria-current', 'page');
    expect(screen.queryByRole('button', { name: '寄送確認資訊給客戶' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '更換月嫂' }));
    const replace = await screen.findByRole('button', { name: '換人' });
    await waitFor(() => expect(replace).toBeEnabled());
    fireEvent.click(replace);
    await screen.findByText('可以辦理更換');
    fireEvent.change(screen.getByLabelText('換人原因（選填）'), { target: { value: '月嫂透過 LINE 通知不接案' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存更換' }));
    await waitFor(() => expect(mocks.replacementApply).toHaveBeenCalledTimes(1));
    if (readbackCase !== 'none') {
      await screen.findByText(readbackCase === 'network' ? '換人後回讀暫時失敗' : '換人已登記，但原推薦仍為有效方案；請重新讀取，不重送換人。');
      expect(mocks.createSingleCaregiverPlan).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: '重新讀取換人後的推薦進度' }));
    }
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /尋找月嫂與詢問意願.*可辦理/ })).toHaveAttribute('aria-current', 'page');
      expect(screen.getByRole('button', { name: /推薦月嫂給客戶確認/ })).toBeEnabled();
    });
    fireEvent.click(await screen.findByRole('button', { name: /推薦月嫂給客戶確認/ }));
    const select = await screen.findByRole('button', { name: '以 月嫂乙 建立正式媒合方案' });
    await waitFor(() => expect(select).toBeEnabled());
    fireEvent.click(select);
    await screen.findByText('正式媒合方案已建立：#52');
    expect(contact.customer_decision).toBe('pending');
    await prepareSending();
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await screen.findByText(/確認資訊發送工作已建立/);
    expect(mocks.sendCustomerConfirmation).toHaveBeenCalledWith(CASE, 52, 0, expect.any(String), expect.any(String));
    await openManual();
    fireEvent.change(screen.getByLabelText('方案 52 客戶決策依據'), { target: { value: '客戶收到新推薦後電話確認接受月嫂乙' } });
    fireEvent.click(screen.getByRole('button', { name: '記錄方案 52 客戶接受' }));
    await waitFor(() => expect(contact.customer_decision).toBe('accepted'));
    expect(mocks.recordCustomerDecision).toHaveBeenCalledWith(CASE, 52, 1, 'accepted', expect.any(String), expect.any(String), 'operator-1');
    expect(originalAcceptance.customer_decision).toBe('accepted');
    expect(originalAcceptance.plan.id).toBe(51);
    expect(mocks.replacementApply).toHaveBeenCalledTimes(1);
  });

  it('依寄送順序預覽兩位月嫂的個人網頁和三份案件資訊', async () => {
    contact.customer_profiles_status = null;
    const loadPreview = mocks.previewCustomerConfirmation.getMockImplementation()!;
    mocks.previewCustomerConfirmation.mockImplementation(async (...args) => ({
      ...await loadPreview(...args),
      caregiver_web_profiles: [profilePreview(8892, '月嫂甲'), profilePreview(8893, '月嫂乙')],
    }));
    vi.mocked(staffWebProfileClient.publishedProfile)
      .mockResolvedValueOnce({ name: '月嫂甲', groups: [{
        category: 'certificate', images: [{ item_name: '照護證照', image_entry: 11, image_version: 2 }],
      }] })
      .mockResolvedValueOnce({ name: '月嫂乙', groups: [] });
    vi.spyOn(staffWebProfileClient, 'publishedImage').mockResolvedValue(new Blob(['photo'], { type: 'image/png' }));
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:staff-profile-test');
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
    await openExisting();
    const view = await screen.findByRole('button', { name: '查看客戶確認資訊' });
    await waitFor(() => expect(view).toBeEnabled());
    expect(screen.queryByLabelText('方案 51 客戶決策依據')).not.toBeInTheDocument();
    fireEvent.click(view);
    const info = screen.getByRole('region', { name: '客戶確認資訊' });
    const preview = within(info).getByRole('region', { name: '客戶確認資訊預覽' });
    expect(await within(preview).findByRole('img', { name: '照護證照' })).toHaveAttribute('src', 'blob:staff-profile-test');
    expect(within(preview).getByRole('heading', { name: '證照' })).toBeInTheDocument();
    expect(within(preview).queryByRole('heading', { name: '照片' })).not.toBeInTheDocument();
    expect(within(preview).getByRole('button', { name: '上一頁' })).toBeDisabled();
    fireEvent.click(within(preview).getByRole('button', { name: '下一頁' }));
    expect(await within(preview).findByRole('heading', { name: '月嫂乙' })).toBeInTheDocument();
    expect(revoke).toHaveBeenCalledWith('blob:staff-profile-test');
    fireEvent.click(within(preview).getByRole('button', { name: '下一頁' }));
    expect(within(preview).getByText('客戶付款約定')).toBeInTheDocument();
    expect(within(preview).getByText('NT$ 48,000')).toBeInTheDocument();
    fireEvent.click(within(preview).getByRole('button', { name: '下一頁' }));
    expect(within(preview).getByText('清淡')).toBeInTheDocument();
    fireEvent.click(within(preview).getByRole('button', { name: '每週服務說明' }));
    expect(within(preview).getByRole('table')).toHaveTextContent('40 小時');
    expect(within(preview).getByText('接受此配對')).toBeInTheDocument();
    expect(within(preview).getByText('如有配對疑問，請直接在此官方帳號聊天室留言。')).toBeInTheDocument();
    expect(within(preview).queryByText('專人協助／進一步了解')).not.toBeInTheDocument();
    expect(within(preview).getByRole('button', { name: '下一頁' })).toBeDisabled();
    expect(within(preview).queryByRole('button', { name: '共用回覆卡' })).not.toBeInTheDocument();
    fireEvent.click(within(info).getByRole('button', { name: '收起客戶確認資訊預覽' }));
    expect(within(info).queryByRole('region', { name: '客戶確認資訊預覽' })).not.toBeInTheDocument();
    expect(view).toHaveFocus();
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
    expect(screen.queryByText('其他處理')).not.toBeInTheDocument();
    expect(screen.queryByText('更換推薦人選')).not.toBeInTheDocument();
  });

  it('客戶版訂單資訊一在其他約定下方顯示深藍粗體專屬帳號，資訊二不顯示', async () => {
    const original = mocks.previewCustomerConfirmation.getMockImplementation()!;
    const bankSection = { title: '案件專屬匯款帳號', rows: [['收款銀行', '永豐銀行（807）'], ['匯款帳號', '00000000000000']] };
    mocks.previewCustomerConfirmation.mockImplementation(async (...args) => {
      const data = await original(...args);
      return { ...data, order_information_1: [{
        ...data.order_information_1[0], line_sections: [
          ...data.order_information_1[0].line_sections,
          { title: '其他約定', rows: [['注意事項', '無']] }, bankSection,
        ],
      }] };
    });
    await openExisting();
    fireEvent.click(await screen.findByRole('button', { name: '查看客戶確認資訊' }));
    const region = screen.getByRole('region', { name: '客戶確認資訊預覽' });
    fireEvent.click(await within(region).findByRole('button', { name: '下一頁' }));
    const headers = within(region).getAllByRole('heading').map(node => node.textContent);
    expect(headers.indexOf('案件專屬匯款帳號')).toBe(headers.indexOf('其他約定') + 1);
    expect(within(region).getByText('00000000000000')).toHaveStyle({ color: '#1E3A8A', fontWeight: 'bold' });
    fireEvent.click(within(region).getByRole('button', { name: '下一頁' }));
    expect(within(region).queryByText('案件專屬匯款帳號')).not.toBeInTheDocument();
  });

  it('月嫂預覽即使誤傳客戶專屬帳號區塊仍不顯示', () => {
    const sections = [
      { title: '月嫂薪資', rows: [['預估總薪資', 'NT$ 48,000']] as [string, string][] },
      { title: '案件專屬匯款帳號', rows: [['匯款帳號', '00000000000000']] as [string, string][] },
    ];
    render(<><OrderPreviewSections sections={sections} /><CandidateInformationDocument kind={1} sections={sections} /></>);
    expect(screen.getAllByText('月嫂薪資')).toHaveLength(2);
    expect(screen.queryByText('案件專屬匯款帳號')).not.toBeInTheDocument();
    expect(screen.queryByText('00000000000000')).not.toBeInTheDocument();
  });

  it('客戶尚未綁定 LINE 時仍可查看訂單資訊，寄送按鈕停用', async () => {
    contact.customer_profiles_status = 'sent';
    const preview = mocks.previewCustomerConfirmation.getMockImplementation()!;
    mocks.previewCustomerConfirmation.mockImplementation(async (...args) => ({
      ...await preview(...args),
      blockers: ['客戶尚未完成 LINE 綁定。'], send_allowed: false,
    }));
    await openExisting();
    expect(await screen.findByText('客戶尚未完成 LINE 綁定。')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '查看客戶確認資訊' }));
    const region = screen.getByRole('region', { name: '客戶確認資訊預覽' });
    expect(await within(region).findByRole('heading', { name: '月嫂甲' })).toBeInTheDocument();
    fireEvent.click(within(region).getByRole('button', { name: '下一頁' }));
    expect(within(region).getByText('客戶付款約定')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重新寄送確認資訊給客戶' })).toBeDisabled();
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });

  it('保存日期更新即使方案及溝通版本相同，也重讀確認內容且保留訊息草稿', async () => {
    exists = true;
    contact.customer_profiles_status = null;
    const view = render(<OrderFormalRecommendationPanel caseNo={CASE} revision={0} />);
    const information = await screen.findByRole('button', { name: '查看客戶確認資訊' });
    await waitFor(() => expect(information).toBeEnabled());
    fireEvent.click(screen.getByText('調整寄送訊息'));
    fireEvent.change(screen.getByLabelText('方案 51 確認資訊備註'), { target: { value: '保留這次確認訊息' } });
    fireEvent.click(information);
    fireEvent.click(await screen.findByRole('button', { name: '每週服務說明' }));
    expect(screen.getByRole('table')).toHaveTextContent('40 小時');

    const previous = mocks.previewCustomerConfirmation.mock.results.at(-1)!;
    const data = await previous.value;
    mocks.previewCustomerConfirmation.mockResolvedValue({ ...data, weekly_service_rows: [{
      ...data.weekly_service_rows[0], service_hours_per_day: 8.5, weekly_work_days: 1, weekly_hours: 8.5,
    }] });
    view.rerender(<OrderFormalRecommendationPanel caseNo={CASE} revision={1} />);
    await waitFor(() => expect(screen.getByRole('table')).toHaveTextContent('8.5 小時'));
    expect(screen.getByLabelText('方案 51 確認資訊備註')).toHaveValue('保留這次確認訊息');
    expect(mocks.previewCustomerConfirmation).toHaveBeenLastCalledWith(CASE, 51, 4, expect.anything());
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });

  it('分段方案保留各段欄位並提示尚未就緒的週說明', async () => {
    contact.segments.push({ segment_id: 72, willingness: 'willing' });
    const preview = mocks.previewCustomerConfirmation.getMockImplementation()!;
    mocks.previewCustomerConfirmation.mockImplementation(async (...args) => {
      const data = await preview(...args);
      return {
        ...data,
        order_information_1: [...data.order_information_1, {
          ...data.order_information_1[0], segment_id: 72, staff_id: 8893, staff_name: '月嫂乙',
          line_sections: [{ title: '客戶付款約定', rows: [['客戶應付總額', 'NT$ 24,000']] }],
        }],
        weekly_service_ready: false, weekly_service_row_count: 0, weekly_service_rows: [],
        blockers: ['每週服務說明尚未就緒。'], send_allowed: false,
      };
    });
    await openExisting();
    fireEvent.click(await screen.findByRole('button', { name: '查看客戶確認資訊' }));
    const region = screen.getByRole('region', { name: '客戶確認資訊預覽' });
    fireEvent.click(await within(region).findByRole('button', { name: '下一頁' }));
    expect(within(region).getByRole('heading', { name: /月嫂甲/ })).toBeInTheDocument();
    expect(within(region).getByRole('heading', { name: /月嫂乙/ })).toBeInTheDocument();
    expect(within(region).getByText('NT$ 24,000')).toBeInTheDocument();
    fireEvent.click(within(region).getByRole('button', { name: '每週服務說明' }));
    expect(within(region).getByRole('status')).toHaveTextContent('每週服務說明尚未就緒');
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });

  it('尚未發布照片的月嫂網頁只顯示姓名，確認資訊可寄送', async () => {
    contact.customer_profiles_status = null;
    mocks.previewCustomerConfirmation.mockResolvedValue({
      case_no: CASE, plan_id: 51, expected_version: 4,
      order_information_1_ready: true, order_information_2_ready: true,
      weekly_service_ready: true, weekly_service_row_count: 1,
      special_leave_reminders: [],
      order_information_1: [{ segment_id: 71, staff_id: 8892, staff_name: '月嫂甲', text: '訂單資訊－1',
        line_sections: [{ title: '客戶付款約定', rows: [['客戶應付總額', 'NT$ 48,000']] }] }],
      order_information_2: [{ segment_id: 71, staff_id: 8892, staff_name: '月嫂甲', text: '訂單資訊－2',
        line_sections: [{ title: '飲食與照護需求', rows: [['飲食習慣', '清淡']] }] }],
      weekly_service_rows: [{ serial_number: 1, staff_name: '月嫂甲', week_start_date: '2026-09-01', week_end_date: '2026-09-07', service_hours_per_day: 8, weekly_work_days: 5, weekly_hours: 40, special_leave_text: '' }],
      caregiver_web_profiles: [profilePreview(8892, '月嫂甲')],
      blockers: [],
      send_allowed: true,
    });

    await openExisting();

    fireEvent.click(await screen.findByRole('button', { name: '查看客戶確認資訊' }));
    const region = screen.getByRole('region', { name: '客戶確認資訊預覽' });
    expect(await within(region).findByRole('heading', { name: '月嫂甲' })).toBeInTheDocument();
    expect(within(region).queryByRole('img')).not.toBeInTheDocument();
    const send = screen.getByRole('button', { name: '寄送確認資訊給客戶' });
    expect(send).toBeEnabled();
    expect(mocks.sendCustomerConfirmation).not.toHaveBeenCalled();
  });
});
