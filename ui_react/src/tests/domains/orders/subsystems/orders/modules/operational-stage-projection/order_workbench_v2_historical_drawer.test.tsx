import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ComponentProps } from 'react';
import { FinancePage } from '../../../../../../../pages/FinancePage';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';
import type { HistoricalAttributionPreview, HistoricalServiceAccountingQuery } from '../../../../../../../api/orders/historical_service_accounting_client';
import { historicalCompletionClient } from '../../../../../../../api/orders/historical_completion_client';
import { clientReceiptQueryClient } from '../../../../../../../api/client_finance/client_receipt_query_client';
import { accountsPayableQueryClient } from '../../../../../../../api/accounts_payable/accounts_payable_query_client';
import { RECEIPT_RESPONSE } from '../../../../../../fixtures/finance/finance_query_contract_fixtures';
import { HistoricalOrderAdoptionEvidenceSchema } from '../../../../../../../api/orders/historical_adoption_evidence_schemas';
import { CORE_STAGE_CODES, SUBSTATUS_BY_STAGE_STATUS, type CoreStageCode } from '../../../../../../../api/orders/order_core_stage_projection_schemas';
import { OrderWorkbenchV2Drawer } from '../../../../../../../components/OrderWorkbenchV2Drawer';
import { StaffIdentityProvider } from '../../../../../../../components/StaffIdentityProvider';
import { OrderWorkbenchV2Page } from '../../../../../../../pages/OrderWorkbenchV2Page';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import type { CustomerConfirmationPreview } from '../../../../../../../api/scheduling/matching_plan_communication_client';

const mocks = vi.hoisted(() => ({
  core: vi.fn(),
  detail: vi.fn(),
  terms: vi.fn(),
  assignment: vi.fn(),
  evidence: vi.fn(),
  baseline: vi.fn(),
  accounting: vi.fn(),
  attributionPreview: vi.fn(),
  attributionApply: vi.fn(),
  intakeCompletion: vi.fn(),
  intakeApply: vi.fn(),
  restartQuery: vi.fn(),
  restartPreview: vi.fn(),
  restartApply: vi.fn(),
  serviceDatesRender: vi.fn(),
  actualStartRender: vi.fn(),
  matchingPlan: vi.fn(),
  matchingContact: vi.fn(),
  matchingPreview: vi.fn(),
  candidatePool: vi.fn(),
  rematchPreview: vi.fn(),
  rematchApply: vi.fn(),
  summaries: vi.fn(),
  getStart: vi.fn(), getCalendar: vi.fn(), previewStart: vi.fn(), applyStart: vi.fn(),
  getDates: vi.fn(), calculate: vi.fn(), previewDates: vi.fn(), applyDates: vi.fn(),
}));
vi.mock('../../../../../../../api/orders/service_before_rematch_client', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../../../../../../api/orders/service_before_rematch_client')>(),
  serviceBeforeRematchClient: { preview: mocks.rematchPreview, apply: mocks.rematchApply, result: vi.fn() },
}));
vi.mock('../../../../../../../api/staff_directory/staff_directory_client', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../../../../api/staff_directory/staff_directory_client')>(),
  loadActiveStaffIds: vi.fn(async () => new Set([42, 43])),
}));
const dateWorkspace = vi.hoisted(() => ({ live: false }));

vi.mock('../../../../../../../api/orders/order_core_stage_projection_client', () => ({
  orderCoreStageProjectionClient: { getCoreStageTimelines: mocks.core },
}));
vi.mock('../../../../../../../api/orders/order_query_client', () => ({
  loadAllOrderSummaries: mocks.summaries,
  ordersQueryClient: {
    getOrderDetail: mocks.detail,
    getOrderTerms: mocks.terms,
    getAssignmentPlan: mocks.assignment,
    getOrderSummaries: vi.fn(),
    getActualStart: mocks.getStart,
    getOrderCalendarDetail: mocks.getCalendar,
  },
}));
vi.mock('../../../../../../../api/orders/order_actual_start_client', () => ({ orderActualStartClient: { preview: mocks.previewStart, apply: mocks.applyStart } }));
vi.mock('../../../../../../../api/orders/order_mutation_client', () => ({ ordersMutationClient: { getServiceDates: mocks.getDates, previewServiceDates: mocks.previewDates, applyServiceDates: mocks.applyDates } }));
vi.mock('../../../../../../../api/scheduling/schedule_precision_client', () => ({ schedulePrecisionClient: { calculate: mocks.calculate } }));
vi.mock('../../../../../../../api/client_finance/deposit_skip_client', () => ({ depositSkipClient: {
  query: vi.fn(async (caseNo: string) => ({ case_no: caseNo, deposit_required_ntd: 0, deposit_net_received_ntd: 0, unpaid_progression_allowed: false, blockers: ['deposit_skip.deposit_obligation_required'] })),
  preview: vi.fn(), apply: vi.fn(),
} }));
vi.mock('../../../../../../../api/scheduling/service_arrangement_status_client', () => ({ serviceArrangementStatusClient: {
  completion: vi.fn(async (caseNo: string) => ({ case_no: caseNo, current_status: '訂單成立', completion_instant: null, state: 'awaiting_schedule', blockers: [] })),
} }));
vi.mock('../../../../../../../api/scheduling/waiting_deposit_lock_client', () => ({
  waitingDepositLockClient: { queryPlan: mocks.matchingPlan },
}));
vi.mock('../../../../../../../api/scheduling/matching_plan_communication_client', () => ({
  matchingPlanCommunicationClient: { queryContactState: mocks.matchingContact, previewCustomerConfirmation: mocks.matchingPreview },
}));
vi.mock('../../../../../../../api/scheduling/candidate_contact_pool_client', () => ({
  candidateContactPoolClient: { query: mocks.candidatePool },
}));
vi.mock('../../../../../../../api/orders/historical_adoption_evidence_client', () => ({
  historicalAdoptionEvidenceClient: { queryByCase: mocks.evidence },
}));
vi.mock('../../../../../../../api/orders/historical_operational_baseline_client', () => ({
  historicalOperationalBaselineClient: { queryByCase: mocks.baseline },
}));
vi.mock('../../../../../../../api/orders/historical_service_accounting_client', () => ({
  historicalServiceAccountingClient: {
    query: mocks.accounting,
    previewAttribution: mocks.attributionPreview,
    applyAttribution: mocks.attributionApply,
    queryPrecisionRestart: mocks.restartQuery,
    previewPrecisionRestart: mocks.restartPreview,
    applyPrecisionRestart: mocks.restartApply,
  },
}));
vi.mock('../../../../../../../components/OrderServiceDatesPanel', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../../../../../components/OrderServiceDatesPanel')>();
  return { OrderServiceDatesPanel: (props: ComponentProps<typeof actual.OrderServiceDatesPanel>) => {
    mocks.serviceDatesRender(props);
    return dateWorkspace.live ? <div aria-label="服務日期精算工作區"><actual.OrderServiceDatesPanel {...props} /></div> : <div aria-label="服務日期精算工作區">服務日期精算已開啟</div>;
  } };
});
vi.mock('../../../../../../../components/OrderActualStartPanel', () => ({
  OrderActualStartPanel: (props: { onObserved?: (operation: 'date_only' | 'reschedule') => void; onOpenServiceDates?: () => void }) => {
    mocks.actualStartRender(props);
    return <>
      <button type="button" onClick={props.onOpenServiceDates}>模擬尚未建立排班</button>
      <button type="button" onClick={() => props.onObserved?.('date_only')}>模擬實際開始日正式回讀成功</button>
    </>;
  },
}));
vi.mock('../../../../../../../api/orders/order_intake_completion_client', async () => {
  const actual = await vi.importActual<typeof import('../../../../../../../api/orders/order_intake_completion_client')>(
    '../../../../../../../api/orders/order_intake_completion_client',
  );
  return {
    ...actual,
    orderIntakeCompletionClient: {
      ...actual.orderIntakeCompletionClient,
      previewCompletion: mocks.intakeCompletion,
      applyCompletion: mocks.intakeApply,
    },
  };
});

function stage(code: CoreStageCode, index: number) {
  const baseline = index < 8;
  const current = code === 'confirmed_service_dates';
  const status = baseline ? 'completed' : current ? 'in_progress' : 'not_started';
  return {
    ordinal: index + 1,
    code,
    label: code === 'confirmed_service_dates' ? '服務日期確認' : code,
    owner: baseline ? 'Historical Orders' : current ? 'Orders / Scheduling' : `owner-${code}`,
    status,
    substatus_code: SUBSTATUS_BY_STAGE_STATUS[code][status],
    source: {
      owner: baseline ? 'Historical Orders' : current ? 'Orders / Scheduling' : `source-${code}`,
      identity: baseline ? 'baseline:event:9' : `${code}:CASE-FUTURE`,
      version: 9,
    },
    occurred_at: null,
    blockers: [],
    warnings: baseline ? [{ code: 'historical_baseline_completed', message: '歷史訂單已略過此前置作業；未補造原流程 owner 事件。' }] : [],
    available_read_actions: current ? [{ action_id: 'orders.terms.query', method: 'GET', path: '/api/v1/orders/CASE-FUTURE/terms' }] : [],
    availability_reason: null,
  };
}

function timeline(lifecycleStatus = '歷史訂單－未服務') {
  return {
    case_no: 'CASE-FUTURE',
    base_revision: 12,
    lifecycle_status: lifecycleStatus,
    branch_type: 'historical',
    current_core_stage_code: null,
    current_core_stage_ordinal: null,
    historical_current_owner_stage_code: 'confirmed_service_dates',
    historical_current_owner_stage_ordinal: 9,
    core_stages: CORE_STAGE_CODES.map(stage),
    source_projection_digest: 'a'.repeat(64),
  };
}

function canonicalEvidence() {
  return {
    case_no: 'CASE-FUTURE',
    receipt_id: 77,
    receipt_identity: 'historical-order-adoption-receipt:77',
    evidence_owner: 'Historical Orders Adoption',
    source_identity: 'historical-orders:sheet:row:17',
    source_fingerprint: 'c'.repeat(64),
    preview_fingerprint: 'd'.repeat(64),
    historical_source_status: 'deposit_paid',
    operational_baseline_step: 9,
    source_start_date: '2026-09-03',
    source_end_date: '2026-09-22',
    source_period_availability: 'available',
    paired_staff: [{
      caregiver_ordinal: 1,
      staff_name: '陳月嫂',
      staff_id: 42,
      resolution: 'evidence_only',
      source_start_date: '2026-09-03',
      source_end_date: '2026-09-22',
      assignment_id: null,
    }],
    paired_staff_availability: 'available',
  };
}

function orderDetail(orderStatus = '歷史訂單－未服務') {
  return {
    case_no: 'CASE-FUTURE', client_id: 1, staff_id: null, client_name: '正式客戶', staff_name: null,
    order_status: orderStatus, identity_status: '一般市民', cancel_reason: null, line_group_id: null,
    contract_identity: null, actual_start_date: null, actual_end_date: null, deposit_date: null,
    start_date: '2026-09-03', end_date: '2026-09-22', service_days: 20, service_hours_per_day: 9,
    deposit_service_days: null, floor_fee: 0, custom_rest_dates: null,
  };
}

function useLiveDateWorkspace() {
  dateWorkspace.live = true;
  sessionClient.setSession('synthetic-historical-workspace', { id: 7, username: 'historical-test', display_name: '測試工會人員', role: 'admin' });
  let orderVersion = 12;
  let actualStart: string | null = null;
  const days = (start: string, count: number) => Array.from({ length: count }, (_, i) => new Date(Date.parse(`${start}T00:00:00Z`) + i * 86400000).toISOString().slice(0, 10));
  const terms = mocks.terms.getMockImplementation()!;
  mocks.terms.mockImplementation(async () => ({ ...await terms(), order_version: orderVersion }));
  const restart = mocks.restartApply.getMockImplementation()!;
  mocks.restartApply.mockImplementation(async (...args) => { const receipt = await restart(...args); orderVersion = receipt.order_version; return receipt; });
  mocks.getStart.mockImplementation(async () => ({ case_no: 'CASE-FUTURE', current_actual_start_date: actualStart, planned_start_date: '2026-09-03', service_data_locked: false,
    order_version: orderVersion, scheduling_version: 4, scheduling_generation: 2, client_finance_version: 2, payroll_version: 2, has_formal_assignments: false }));
  mocks.getCalendar.mockResolvedValue({ case_no: 'CASE-FUTURE', service_mode: '連續服務', original_service_type: '連續服務' });
  mocks.getDates.mockImplementation(async () => ({ case_no: 'CASE-FUTURE', order_version: orderVersion, scheduling_version: 4,
    contracted_service_days: 20, suggested_dates: [], selectable_dates: days(actualStart ?? '2026-09-03', 40), current_version: null,
    current_dates: [], bound_staff: [{ staff_id: 42, staff_name: '陳月嫂' }],
    arrangement_pending: false, historical_schedule_pending: true }));
  mocks.calculate.mockImplementation(async ({ actual_start_date }) => ({ actual_start_date, actual_end_date: days(actual_start_date, 20)[19], target_service_days: 20,
    total_calendar_days: 20, actual_work_days_count: 20, rest_days_count: 0, national_holidays_found: [], total_estimated_salary: null, weekly_stats: [],
    day_by_day: days(actual_start_date, 20).map((date, i) => ({ date, day_num: i + 1, is_work_day: true, is_rest_day: false, holiday_name: null })) }));
  mocks.previewStart.mockImplementation(async (_caseNo, { new_actual_start_date }) => ({ operation: 'date_only', case_no: 'CASE-FUTURE', before_actual_start_date: actualStart,
    after_actual_start_date: new_actual_start_date, order_version: orderVersion, scheduling_version: 4, scheduling_generation: 2,
    client_finance_version: 2, payroll_version: 2, preview_fingerprint: '2'.repeat(64) }));
  mocks.applyStart.mockImplementation(async (caseNo, payload) => {
    expect(caseNo).toBe('CASE-FUTURE');
    expect(payload.expected_order_version).toBe(orderVersion);
    expect(payload.preview_fingerprint).toBe('2'.repeat(64));
    actualStart = payload.new_actual_start_date; orderVersion++;
    mocks.detail.mockResolvedValue({ ...orderDetail('訂單成立'), actual_start_date: actualStart });
    return { operation: 'date_only', case_no: caseNo, actual_start_date: actualStart, order_version: orderVersion,
      scheduling_version: 4, scheduling_generation: 2, client_finance_version: 2, payroll_version: 2, preview_fingerprint: payload.preview_fingerprint, changed: true };
  });
}

function completedAccounting(): HistoricalServiceAccountingQuery {
  return {
    case_no: 'CASE-FUTURE', lifecycle_status: '歷史訂單－服務完成', lifecycle_version: 12,
    adoption_receipt_id: 77, adoption_source_identity: 'historical-orders:sheet:row:17',
    historical_day_revision: 0, client_finance_version: 2, payroll_version: 2,
    contracted_service_days: 2, service_hours_per_day: 9, contractual_floor_fee_ntd: 0,
    client_identity_status: '一般市民', schedule_period: { start_date: '2026-09-03', end_date: '2026-09-06' },
    assignments: [{ assignment_identity: 'assignment:42', staff_id: 42, staff_name: '陳月嫂',
      policy_version: 'historical-rate:1', policy_kind: 'citizen', hourly_rate_ntd: 300, actual_service_days: 2 }],
  };
}

function attributionPreview(overrides: Partial<HistoricalAttributionPreview> = {}): HistoricalAttributionPreview {
  return {
    accounting_pending: [], client_delta_ntd: null, subsidy_delta_ntd: null,
    service_facts: [], caregivers: [], paid_obligations: [], manual_amounts: [], funding: [],
    reopen_accounting: false, preview_fingerprint: 'a'.repeat(64), ...overrides,
  };
}

function openCompletedDrawer(facts: HistoricalServiceAccountingQuery = completedAccounting()) {
  mocks.detail.mockResolvedValue(orderDetail(facts.lifecycle_status));
  mocks.core.mockResolvedValue({ items: [timeline(facts.lifecycle_status)] });
  mocks.accounting.mockResolvedValue(facts);
  window.history.replaceState(null, '', '#order-workbench-v2?case=CASE-FUTURE&work=service&from=clients');
  return render(<StaffIdentityProvider><OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} /></StaffIdentityProvider>);
}

async function openHistoricalSection() {
  fireEvent.click(await screen.findByRole('button', { name: '查看歷史服務與帳務' }));
}

async function previewHistoricalOrderStart() {
  await configureHistoricalCalendarDirectory();
  const facts = { ...completedAccounting(), can_correct_order_actual_start_date: true, order_actual_start_date: '2026-09-03' };
  const command = { caregivers: [], order_actual_start_date: '2026-09-02', evidence: '服務紀錄' };
  const preview = attributionPreview({ order_actual_start_date_change: { before: '2026-09-03', after: command.order_actual_start_date } });
  mocks.attributionPreview.mockResolvedValue(preview);
  openCompletedDrawer(facts);
  await openHistoricalSection();
  const entry = await screen.findByRole('button', { name: '更正排班與薪資' });
  await waitFor(() => expect(entry).toBeEnabled());
  fireEvent.click(entry);
  const editor = within(screen.getByRole('region', { name: '更正排班與薪資' }));
  fireEvent.click(editor.getByRole('button', { name: '更正全案實際開始日' }));
  fireEvent.change(editor.getByLabelText('更正後的全案實際開始日'), { target: { value: command.order_actual_start_date } });
  fireEvent.change(editor.getByLabelText('服務日期依據'), { target: { value: command.evidence } });
  fireEvent.change(editor.getByLabelText('更正原因（選填）'), { target: { value: '核對原始紀錄' } });
  fireEvent.click(editor.getByRole('button', { name: '預覽實際開始日更正' }));
  await editor.findByText('原日期 2026-09-03，儲存日期 2026-09-02');
  return { editor, command, preview, facts };
}

async function configureHistoricalCalendarDirectory() {
  const directory = await import('../../../../../../../api/staff_directory/staff_directory_client');
  const calendar = await import('../../../../../../../api/scheduling/scheduling_current_client');
  vi.spyOn(directory, 'loadAllStaffDirectoryPages').mockResolvedValue({
    items: [{ id: 42, name: '陳月嫂', phone: null, education: null }, { id: 43, name: '林月嫂', phone: null, education: null }], next_cursor: null,
  });
  vi.spyOn(calendar.schedulingCurrentClient, 'queryCurrentCalendar').mockImplementation(async query => ({
    staff_id: query.staffId, range_start: query.rangeStart, range_end: query.rangeEnd, evaluated_at: '2026-11-30T00:00:00Z',
    assignments: [], days: [], case_versions: [], projection_token: 'b'.repeat(64),
  }));
}

async function openHistoricalDateDraft() {
  await configureHistoricalCalendarDirectory();
  const facts = completedAccounting();
  openCompletedDrawer(facts);
  await openHistoricalSection();
  const entry = await screen.findByRole('button', { name: '更正排班與薪資' });
  await waitFor(() => expect(entry).toBeEnabled());
  fireEvent.click(entry);
  const editor = screen.getByRole('region', { name: '更正排班與薪資' });
  const add = within(editor).getByRole('button', { name: /新增月嫂/ });
  await waitFor(() => expect(add).toBeEnabled());
  fireEvent.click(add);
  fireEvent.change(within(editor).getByRole('combobox', { name: '選擇月嫂' }), { target: { value: '43' } });
  fireEvent.click(within(within(editor).getByRole('region', { name: /陳月嫂/ })).getByRole('button', { name: /服務日期 2026-09-03/ }));
  fireEvent.click(within(within(editor).getByRole('region', { name: /林月嫂/ })).getByRole('button', { name: /服務日期 2026-09-06/ }));
  fireEvent.change(within(editor).getByLabelText('服務日期依據'), { target: { value: '逐日簽到紀錄' } });
  fireEvent.change(within(editor).getByLabelText('更正原因（選填）'), { target: { value: '核對後更正' } });
  return { editor, facts, serviceDates: [{ staff_id: 42, service_dates: ['2026-09-03'] }, { staff_id: 43, service_dates: ['2026-09-06'] }] };
}

describe('historical Drawer immutable evidence boundary', () => {
  it('同案帳務不提供手動完成，返回案件時回讀 owner 已投影的完成狀態', async () => {
    let status = '歷史訂單－服務完成';
    mocks.core.mockImplementation(async () => ({ items: [timeline(status)] }));
    mocks.detail.mockImplementation(async () => orderDetail(status));
    mocks.summaries.mockImplementation(async () => ({ items: [{ case_no: 'CASE-FUTURE', client_name: '正式客戶', order_status: status,
      staff_name: null, identity_status: null, start_date: '2026-09-03', end_date: '2026-09-22', actual_start_date: null, actual_end_date: null,
      service_days: 20, total_employer_self_pay_payable: null }], next_cursor: null, etag: 'a'.repeat(64) }));
    vi.spyOn(clientReceiptQueryClient, 'query').mockResolvedValue({ ...RECEIPT_RESPONSE.data, case_no: 'CASE-FUTURE' });
    vi.spyOn(accountsPayableQueryClient, 'queryCase').mockResolvedValue({ case_no: 'CASE-FUTURE', target_payment_date: '2026-09-01', items: [] });
    const preview = vi.spyOn(historicalCompletionClient, 'preview');
    const apply = vi.spyOn(historicalCompletionClient, 'apply');
    const onObserved = vi.fn();
    const view = render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} onObserved={onObserved} />);
    await screen.findByRole('heading', { name: '服務完工' });
    const entry = screen.getByRole('link', { name: '查看本案帳務 →' });
    expect(entry).toHaveAttribute('href', '#finance?tab=client-receipts&case_no=CASE-FUTURE&from=workbench');
    const readsBefore = mocks.core.mock.calls.length;
    act(() => window.history.replaceState(null, '', entry.getAttribute('href')!));
    view.rerender(<FinancePage />);
    const returnEntry = await screen.findByRole('link', { name: '← 返回案件處理' });
    expect(screen.queryByLabelText('完成原因（選填）')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /儲存帳務完成|確認推進至帳務完成/ })).not.toBeInTheDocument();
    expect(preview).not.toHaveBeenCalled();
    expect(apply).not.toHaveBeenCalled();
    expect(returnEntry).toHaveAttribute('href', '#order-workbench-v2?case=CASE-FUTURE');
    status = '歷史訂單－帳務完成';
    act(() => window.history.replaceState(null, '', returnEntry.getAttribute('href')!));
    view.rerender(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} onObserved={onObserved} />);
    await screen.findByRole('heading', { name: '服務完工' });
    expect(mocks.core.mock.calls.length).toBeGreaterThan(readsBefore);
    expect(onObserved).not.toHaveBeenCalled();
    expect(screen.getAllByText(/歷史訂單－帳務完成/).length).toBeGreaterThan(0);
    expect(screen.queryByRole('button', { name: '確認推進至帳務完成' })).not.toBeInTheDocument();
  });

  beforeEach(() => {
    Object.values(mocks).forEach((mock) => mock.mockReset());
    dateWorkspace.live = false;
    orderMutationFlowStore.clearAll();
    mocks.matchingPlan.mockRejectedValue(new ApiHttpError(404, 'not_found', '尚無有效媒合方案'));
    mocks.core.mockResolvedValue({
      items: [timeline()],
      stage_counts: Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, 0])),
      substatus_counts: {},
      historical_lifecycle_counts: { unserved: 1, in_service: 0, service_completed: 0, accounting_completed: 0 },
      next_cursor: null,
      etag: 'b'.repeat(64),
    });
    mocks.detail.mockResolvedValue(orderDetail());
    mocks.terms.mockResolvedValue({
      case_no: 'CASE-FUTURE', order_version: 12, scheduling_version: 4, scheduling_generation: 1,
      client_finance_version: 2, payroll_version: 2, service_data_locked: false,
      terms: {
        planned_start_date: '2026-09-03', service_days: 20, service_hours_per_day: 9,
        requires_cooking: null, floor_fee_ntd: 0,
        service_time: { start_time: null, end_time: null, end_day_offset: null },
      },
    });
    mocks.assignment.mockResolvedValue({
      case_no: 'CASE-FUTURE', order_version: 12, scheduling_version: 4, scheduling_generation: 1,
      client_finance_version: 2, payroll_version: 2, contracted_service_days: 20, service_hours_per_day: 9,
      service_started: false, assignments: [],
    });
    mocks.evidence.mockResolvedValue(canonicalEvidence());
    mocks.baseline.mockResolvedValue({
      order_identity: 'order:CASE-FUTURE', case_no: 'CASE-FUTURE',
      historical_provenance: { source_event_identity: 'historical-source:17', source_version: 1 },
      current_orders_version: 12, baseline_binding_fingerprint: 'e'.repeat(64),
      current_baseline: {
        baseline_event_identity: 'baseline:event:9', selected_step: 9, resulting_orders_version: 12,
        resulting_owner_binding_fingerprint: 'f'.repeat(64),
        step_projection: Array.from({ length: 9 }, (_, index) => ({
          step: index + 1,
          state: index < 8 ? 'historical_baseline_completed' : 'in_progress',
        })),
      },
      allowed_steps: Array.from({ length: 11 }, (_, index) => index + 1),
      evidence_modes: ['retained', 'historical_evidence_unavailable_accepted'],
    });
    mocks.accounting.mockResolvedValue({
      case_no: 'CASE-FUTURE', lifecycle_status: '歷史訂單－未服務', lifecycle_version: 12,
      adoption_receipt_id: 77, adoption_source_identity: 'historical-orders:sheet:row:17',
      historical_day_revision: 0, client_finance_version: 2, payroll_version: 2,
      contracted_service_days: 20, service_hours_per_day: 9, contractual_floor_fee_ntd: 0,
      client_identity_status: '一般市民', assignments: [],
    });
    mocks.intakeCompletion.mockResolvedValue({
      case_no: 'CASE-FUTURE', missing_fields: ['client_name', 'start_date'],
      blockers: ['order_lifecycle_not_intake'], apply_allowed: false,
    });
    const restartQuery = {
      case_no: 'CASE-FUTURE', lifecycle_status: '歷史訂單－未服務',
      order_version: 12, scheduling_version: 4, client_finance_version: 2, payroll_version: 2,
      historical_day_revision: 0, confirmed_service_date_version: null,
      planned_start_date: '2026-09-03', actual_start_date: null, contracted_service_days: 20,
      assignments: [], blockers: [],
    };
    mocks.restartQuery.mockResolvedValue(restartQuery);
    mocks.restartPreview.mockResolvedValue({
      ...restartQuery, target_status: '訂單成立', actual_end_date: null, official_service_dates: [],
      client_finance_resulting_version: 2, payroll_resulting_version: 2, preview_fingerprint: '1'.repeat(64),
    });
    mocks.restartApply.mockImplementation(async () => {
      mocks.detail.mockResolvedValue(orderDetail('訂單成立'));
      mocks.core.mockResolvedValue({
        items: [{ ...timeline('訂單成立'), branch_type: 'normal' }],
        stage_counts: Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, 0])),
        substatus_counts: {},
        historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 },
        next_cursor: null,
        etag: 'c'.repeat(64),
      });
      return {
        case_no: 'CASE-FUTURE', lifecycle_status: '訂單成立', order_version: 13,
        scheduling_version: 5, scheduling_generation: 2, client_finance_version: 2,
        payroll_version: 2, historical_day_revision: 0, preview_fingerprint: '1'.repeat(64), replayed: false,
      };
    });
  });
  afterEach(() => { sessionClient.clearSession(); orderMutationFlowStore.clearAll(); window.history.replaceState(null, '', '#'); vi.restoreAllMocks(); });

  it('future source period 與 evidence-only staff 保留在來源區，formal owner/assignment 不被覆寫', async () => {
    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} />);
    const dialog = screen.getByRole('region', { name: '案件 CASE-FUTURE' });
    const ownerHeading = await within(dialog).findByRole('heading', { name: '歷史案件目前進度' });
    const ownerSection = ownerHeading.closest('section');
    if (!(ownerSection instanceof HTMLElement)) throw new Error('找不到目前正式 owner progression 區');
    expect(within(ownerSection).getByText(/服務日期確認/)).toBeInTheDocument();
    const serviceEntry = within(dialog).getByRole('button', { name: /確認服務日期與排班/ });
    await waitFor(() => expect(serviceEntry).toBeEnabled());
    fireEvent.click(serviceEntry);
    const caseSummary = within(dialog).getByRole('region', { name: '案件摘要' });
    expect(await within(caseSummary).findByText('尚未選定月嫂')).toBeInTheDocument();
    const evidenceRegion = within(dialog).getByRole('heading', { name: '歷史服務資料' }).closest('section')!;
    expect(within(caseSummary).queryByText(/陳月嫂/)).not.toBeInTheDocument();
    expect(within(dialog).queryByRole('region', { name: '案件 CASE-FUTURE 正式指派與排班回讀' })).not.toBeInTheDocument();
    expect(mocks.serviceDatesRender).not.toHaveBeenCalled();
    expect(within(dialog).getAllByText('尚未確認').length).toBeGreaterThan(0);

    expect(mocks.evidence).not.toHaveBeenCalled();
    expect(mocks.accounting).not.toHaveBeenCalled();
    const coreReads = [mocks.core, mocks.detail, mocks.terms, mocks.assignment];
    expect(coreReads.map(read => read.mock.calls.length)).toEqual([1, 1, 1, 1]);
    await openHistoricalSection();
    expect(await within(evidenceRegion).findByText(/2026-09-03 → 2026-09-22/)).toBeInTheDocument();
    expect(mocks.evidence).toHaveBeenCalledTimes(1);
    expect(mocks.accounting).toHaveBeenCalledTimes(1);
    expect(coreReads.map(read => read.mock.calls.length)).toEqual([1, 1, 1, 1]);
    expect(within(evidenceRegion).getByText(/陳月嫂/)).toBeInTheDocument();
    expect(within(evidenceRegion).queryByText(/陳\*嫂/)).not.toBeInTheDocument();
    expect(within(evidenceRegion).getByText(/不代表目前已確認的服務安排/)).toBeInTheDocument();
  });

  it('尚無正式班表時顯示有效媒合人選，實際開始日獨立顯示', async () => {
    mocks.detail.mockResolvedValue(orderDetail('訂單成立'));
    mocks.matchingPlan.mockResolvedValue({ planId: 7, status: 'proposed', activeLockId: null,
      segments: [{ segmentId: 8, sequence: 1, staffId: 42 }] });
    mocks.matchingContact.mockResolvedValue({ plan: { id: 7, case_no: 'CASE-FUTURE' },
      segments: [{ segment_id: 8, staff_id: 42, staff_name: '陳月嫂' }] });
    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="normal" onClose={vi.fn()} />);
    const caseSummary = screen.getByRole('region', { name: '案件摘要' });
    expect(await within(caseSummary).findByText(/陳月嫂/)).toBeInTheDocument();
    expect(within(caseSummary).getByText('實際開始').parentElement).toHaveTextContent('尚未確認');
    expect(within(caseSummary).queryByText(/待建立正式排班|尚未正式指派/)).not.toBeInTheDocument();
  });

  it('shows failed formal reads as unavailable while retaining the historical source period', async () => {
    mocks.detail.mockRejectedValue(new Error('order_detail_projection_invalid'));
    mocks.terms.mockRejectedValue(new Error('client_finance_bootstrap_required'));

    const view = render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} />);
    fireEvent.click(await screen.findByRole('button', { name: /確認服務日期與排班/ }));
    await openHistoricalSection();
    await screen.findByText('歷史匯入期間');
    const context = view.container.querySelector('.order-case-context');
    if (!(context instanceof HTMLElement)) throw new Error('找不到案件摘要區');

    expect(context).toHaveTextContent('2026-09-03 → 2026-09-22');
    expect(context).toHaveTextContent('讀取失敗');
    expect(context).not.toHaveTextContent('讀取中');
  });

  it('strict adoption evidence contract 接受 canonical staff_name 並拒絕舊 masked 欄位', () => {
    const canonical = canonicalEvidence();
    const parsed = HistoricalOrderAdoptionEvidenceSchema.parse(canonical);
    expect(parsed.paired_staff[0]?.staff_name).toBe('陳月嫂');

    const legacy = {
      ...canonical,
      paired_staff: [{
        ...canonical.paired_staff[0],
        staff_name: undefined,
        masked_staff_name: '陳*嫂',
      }],
    };
    expect(() => HistoricalOrderAdoptionEvidenceSchema.parse(legacy)).toThrow();
  });

  it('corrects the whole-order start date without a formal schedule and unlocks the verified earlier calendar date', async () => {
    const { editor, command, preview, facts } = await previewHistoricalOrderStart();
    expect(mocks.attributionPreview).toHaveBeenCalledWith(facts.case_no, command);
    expect(mocks.attributionApply).not.toHaveBeenCalled();
    mocks.attributionApply.mockImplementation(async () => {
      mocks.accounting.mockResolvedValue({ ...facts, lifecycle_version: facts.lifecycle_version + 1,
        order_actual_start_date: command.order_actual_start_date,
        schedule_period: { start_date: command.order_actual_start_date, end_date: '2026-09-06' } });
      return { case_no: facts.case_no, resulting_historical_day_revision: 0,
        resulting_client_finance_version: 2, resulting_payroll_version: 2,
        total_actual_service_days: null, client_obligation_amount_ntd: null, staff_obligation_amount_ntd: null,
        preview_fingerprint: preview.preview_fingerprint, accounting_pending: [], replayed: false,
        order_actual_start_date: command.order_actual_start_date };
    });
    fireEvent.click(editor.getByRole('button', { name: '確認更正' }));
    await screen.findByText('全案實際開始日已更新。');
    expect(mocks.attributionApply).toHaveBeenCalledWith(facts.case_no, command, preview, '核對原始紀錄', expect.any(String), false);
    const reopen = screen.getByRole('button', { name: '更正排班與薪資' });
    await waitFor(() => expect(reopen).toBeEnabled());
    fireEvent.click(reopen);
    const calendar = within(screen.getByRole('region', { name: '更正排班與薪資' }));
    expect(calendar.getByRole('button', { name: /服務日期 2026-09-02/ })).toBeEnabled();
  });

  it('refreshes the historical drawer when an official schedule supersedes a manual date preview', async () => {
    const { editor, facts } = await previewHistoricalOrderStart();
    mocks.attributionApply.mockImplementation(async () => {
      mocks.accounting.mockResolvedValue({ ...facts, can_correct_order_actual_start_date: false,
        official_service_dates: [{ staff_id: 42, service_dates: ['2026-09-03', '2026-09-04'] }] });
      throw new ApiHttpError(409, 'historical_attribution_preview_stale', '請重新預覽');
    });
    fireEvent.click(editor.getByRole('button', { name: '確認更正' }));
    await screen.findByText(/案件資料已變動/);
    const reopen = screen.getByRole('button', { name: '更正排班與薪資' });
    await waitFor(() => expect(reopen).toBeEnabled());
    fireEvent.click(reopen);
    expect(screen.queryByRole('button', { name: '更正全案實際開始日' })).not.toBeInTheDocument();
  });

  it.each(['歷史訂單－未服務', '歷史訂單－服務中'])('%s keeps the blocked intake drawer open and restarts through owner Preview / Apply / readback', async (status) => {
    useLiveDateWorkspace();
    mocks.detail.mockResolvedValue(orderDetail(status));
    mocks.core.mockResolvedValue({
      items: [timeline(status)],
      stage_counts: Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, 0])),
      substatus_counts: {},
      historical_lifecycle_counts: { unserved: status === '歷史訂單－未服務' ? 1 : 0, in_service: status === '歷史訂單－服務中' ? 1 : 0, service_completed: 0, accounting_completed: 0 },
      next_cursor: null,
      etag: 'b'.repeat(64),
    });
    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} />);
    const restart = await screen.findByRole('button', { name: '前往重啟正常流程' });
    fireEvent.click(screen.getByRole('button', { name: /確認客戶與服務需求/ }));
    const intake = screen.getByRole('region', { name: '進件缺件摘要' });
    expect(await within(intake).findByText('order_lifecycle_not_intake')).toBeInTheDocument();
    expect(within(intake).getByRole('link', { name: '前往補齊案件資料 →' })).toHaveAttribute('href', '#clients?case=CASE-FUTURE&field=intake&from=workbench');
    expect(within(intake).queryByRole('button', { name: '確認完成進件補齊' })).not.toBeInTheDocument();
    expect(screen.getByRole('region', { name: '案件 CASE-FUTURE' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    const detailReadsBeforeRestart = mocks.detail.mock.calls.length;
    fireEvent.click(restart);
    await screen.findByText(/已重啟正常流程並正式回讀；已接續到服務日期精算/);
    expect(mocks.restartQuery).not.toHaveBeenCalled();
    expect(mocks.restartPreview).toHaveBeenCalledWith('CASE-FUTURE');
    expect(mocks.restartApply).toHaveBeenCalledTimes(1);
    expect(mocks.restartApply).toHaveBeenCalledWith(
      expect.objectContaining({ case_no: 'CASE-FUTURE', preview_fingerprint: '1'.repeat(64) }),
      expect.stringContaining('案件處理頁'),
    );
    expect(mocks.restartPreview.mock.invocationCallOrder[0]).toBeLessThan(mocks.restartApply.mock.invocationCallOrder[0]!);
    expect(mocks.detail.mock.invocationCallOrder.at(-1)).toBeGreaterThan(mocks.restartApply.mock.invocationCallOrder[0]!);
    await waitFor(() => expect(screen.queryByRole('button', { name: '前往重啟正常流程' })).not.toBeInTheDocument());
    expect(await screen.findByLabelText('服務日期精算工作區')).toBeInTheDocument();
    expect(mocks.serviceDatesRender).toHaveBeenLastCalledWith(
      expect.objectContaining({ calculationRevision: 1 }),
    );
    expect(mocks.detail).toHaveBeenCalledTimes(detailReadsBeforeRestart + 1);
    const startInput = await screen.findByLabelText('實際開始日');
    await waitFor(() => expect(startInput).toHaveValue('2026-09-03'));
    expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
    fireEvent.change(startInput, { target: { value: '' } });
    expect(screen.queryByRole('button', { name: /排班結果與代班/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存班表' })).toBeDisabled();
    expect(startInput).toHaveValue('');
    expect(await screen.findByLabelText('服務日期精算工作區')).toBeInTheDocument();
    await act(async () => { fireEvent.change(startInput, { target: { value: '2026-09-04' } }); });
    await waitFor(() => expect(screen.getByLabelText('此次選定服務日期摘要')).toHaveTextContent('20 / 20 天'));
    expect(screen.getByRole('button', { name: '儲存班表' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: '儲存實際開始日' })).not.toBeInTheDocument();
    expect(mocks.applyStart).not.toHaveBeenCalled();
    expect(mocks.previewDates).not.toHaveBeenCalled();
    expect(mocks.applyDates).not.toHaveBeenCalled();
    expect(mocks.intakeApply).not.toHaveBeenCalled();
  });

  it.each(['歷史訂單－未服務', '歷史訂單－服務中'])('%s keeps the precision restart UI available without intake blockers', async (status) => {
    mocks.detail.mockResolvedValue(orderDetail(status));
    mocks.intakeCompletion.mockResolvedValue({
      case_no: 'CASE-FUTURE',
      order_status: status,
      order_version: 12,
      missing_fields: [],
      blockers: [],
      apply_allowed: false,
    });
    mocks.core.mockResolvedValue({
      items: [timeline(status)],
      stage_counts: Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, 0])),
      substatus_counts: {},
      historical_lifecycle_counts: { unserved: status === '歷史訂單－未服務' ? 1 : 0, in_service: status === '歷史訂單－服務中' ? 1 : 0, service_completed: 0, accounting_completed: 0 },
      next_cursor: null,
      etag: 'b'.repeat(64),
    });

    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} />);

    const restartRegion = await screen.findByRole('region', { name: '歷史訂單精算天數重啟' });
    expect(within(restartRegion).getByRole('heading', { name: '重啟精算天數' })).toBeInTheDocument();
    expect(within(restartRegion).getByRole('button', { name: '前往重啟正常流程' })).toBeEnabled();
  });

  it('does not Apply when the owner Preview returns blockers', async () => {
    mocks.restartPreview.mockResolvedValue({ blockers: ['historical_restart_not_available'] });
    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} />);
    fireEvent.click(await screen.findByRole('button', { name: '前往重啟正常流程' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('historical_restart_not_available');
    expect(mocks.restartQuery).not.toHaveBeenCalled();
    expect(mocks.restartPreview).toHaveBeenCalledTimes(1);
    expect(mocks.restartApply).not.toHaveBeenCalled();
  });

  it('does not claim success when owner readback has not observed the restart receipt', async () => {
    mocks.restartApply.mockResolvedValue({ lifecycle_status: '訂單成立', replayed: false });
    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} />);
    fireEvent.click(await screen.findByRole('button', { name: '前往重啟正常流程' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('正式案件回讀尚未觀察到');
    expect(screen.queryByText(/已重啟正常流程並回讀確認/)).not.toBeInTheDocument();
  });

  it.each(['返回按鈕', '目前看板導覽'])('重啟收到收據但回讀失敗後，%s 仍重查清單和階段件數', async (entry) => {
    const counts = (current: CoreStageCode) =>
      Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, code === current ? 1 : 0]));
    const first = {
      items: [timeline()], stage_counts: counts('confirmed_service_dates'), substatus_counts: {},
      historical_lifecycle_counts: { unserved: 1, in_service: 0, service_completed: 0, accounting_completed: 0 },
      next_cursor: null, etag: 'b'.repeat(64),
    };
    mocks.core.mockResolvedValue(first);
    mocks.summaries.mockResolvedValue({ items: [], next_cursor: null, etag: 'c'.repeat(64) });
    mocks.restartApply.mockImplementation(async () => {
      mocks.detail.mockRejectedValueOnce(new Error('正式案件回讀暫時失敗'));
      mocks.core.mockResolvedValue({
        ...first,
        items: [{
          ...timeline('訂單成立'), branch_type: 'normal', current_core_stage_code: 'matching_pool',
          current_core_stage_ordinal: 2, historical_current_owner_stage_code: null,
          historical_current_owner_stage_ordinal: null,
        }],
        stage_counts: counts('matching_pool'),
        historical_lifecycle_counts: { ...first.historical_lifecycle_counts, unserved: 0 },
      });
      return { lifecycle_status: '訂單成立', replayed: false };
    });
    const countListQueries = () => mocks.core.mock.calls.filter(([query]) => query.workbench_scope === 'in_progress').length;
    const { rerender } = render(<OrderWorkbenchV2Page />);
    const row = await screen.findByRole('row', { name: '開啟案件 CASE-FUTURE 案件處理' });
    expect(screen.getByRole('button', { name: /^9 待服務 1$/ })).toBeInTheDocument();
    fireEvent.click(row);
    const restart = await screen.findByRole('button', { name: '前往重啟正常流程' });
    await waitFor(() => expect(restart).toBeEnabled());
    fireEvent.click(restart);
    await screen.findByText('正式案件回讀暫時失敗');
    expect(screen.queryByText(/已重啟正常流程並正式回讀/)).not.toBeInTheDocument();
    expect(mocks.restartApply).toHaveBeenCalledTimes(1);
    expect(countListQueries()).toBe(1);

    if (entry === '返回按鈕') fireEvent.click(screen.getByRole('button', { name: /返回待辦看板/ }));
    else rerender(<OrderWorkbenchV2Page homeNavigationRequest={1} />);

    expect(await screen.findByRole('button', { name: /^2 候選池 1$/ })).toBeVisible();
    expect(screen.getByRole('button', { name: /^9 待服務 0$/ })).toBeVisible();
    expect(countListQueries()).toBe(2);
    expect(mocks.restartApply).toHaveBeenCalledTimes(1);
  });

  it.each(['歷史訂單－服務完成', '歷史訂單－帳務完成'])('%s never exposes intake Apply or a restart rollback', async (status) => {
    mocks.detail.mockResolvedValue(orderDetail(status));
    mocks.core.mockResolvedValue({
      items: [timeline(status)],
      stage_counts: Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, 0])),
      substatus_counts: {},
      historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: status === '歷史訂單－服務完成' ? 1 : 0, accounting_completed: status === '歷史訂單－帳務完成' ? 1 : 0 },
      next_cursor: null,
      etag: 'b'.repeat(64),
    });
    mocks.accounting.mockResolvedValue({
      case_no: 'CASE-FUTURE', lifecycle_status: status,
      assignments: [{ assignment_identity: 'assignment:42', staff_id: 42, actual_service_days: 20 }],
    });
    window.history.replaceState(null, '', '#order-workbench-v2?case=CASE-FUTURE&work=service&from=clients');
    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} />);
    await screen.findAllByText(status);
    await openHistoricalSection();
    fireEvent.click(await screen.findByRole('button', { name: status === '歷史訂單－服務完成' ? '更正排班與薪資' : '轉換為多月嫂' }));
    expect(screen.getByRole('region', { name: status === '歷史訂單－服務完成' ? '更正排班與薪資' : '按月嫂天數拆應付' })).toBeVisible();
    expect(screen.queryByRole('button', { name: '前往重啟正常流程' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '確認完成進件補齊' })).not.toBeInTheDocument();
    expect(mocks.restartQuery).not.toHaveBeenCalled();
    expect(mocks.restartApply).not.toHaveBeenCalled();
    expect(mocks.intakeApply).not.toHaveBeenCalled();
  });

  it('單月嫂歷史完工案可選原起訖日之外的實際日期，總數核對後儲存', async () => {
    await configureHistoricalCalendarDirectory();
    const accounting = completedAccounting();
    const facts = {
      ...accounting, contracted_service_days: 12, service_hours_per_day: 4,
      schedule_period: { start_date: '2026-09-03', end_date: '2026-09-14' },
      assignments: [{ ...accounting.assignments[0], actual_service_days: 12 }],
    };
    const serviceDates = ['2026-09-02', ...Array.from({ length: 10 }, (_, index) => `2026-09-${String(index + 4).padStart(2, '0')}`), '2026-09-16'];
    const officialDates = [{ staff_id: 42, service_dates: serviceDates }];
    const caregivers = [{ staff_id: 42, actual_service_days: 12 }];
    const command = { evidence: '逐日簽到紀錄', caregivers, service_dates_by_staff: officialDates };
    const preview = attributionPreview({
      official_service_dates: officialDates,
      caregivers: [{ ...caregivers[0], entitlement_ntd: 14400 }],
    });
    mocks.attributionPreview.mockResolvedValue(preview);
    mocks.attributionApply.mockImplementation(async () => {
      mocks.accounting.mockResolvedValue({
        ...facts, historical_day_revision: 1, client_finance_version: 3, payroll_version: 3, official_service_dates: officialDates,
      });
      return {
        case_no: 'CASE-FUTURE', resulting_historical_day_revision: 1, resulting_client_finance_version: 3, resulting_payroll_version: 3,
        total_actual_service_days: 12, client_obligation_amount_ntd: 0, staff_obligation_amount_ntd: 14400,
        preview_fingerprint: preview.preview_fingerprint, accounting_pending: [], replayed: false,
      };
    });
    openCompletedDrawer(facts);
    await openHistoricalSection();
    const entry = await screen.findByRole('button', { name: '更正排班與薪資' });
    await waitFor(() => expect(entry).toBeEnabled());
    fireEvent.click(entry);

    const editor = within(screen.getByRole('region', { name: '更正排班與薪資' }));
    const calendar = within(editor.getByRole('region', { name: /陳月嫂/ }));
    const previewButton = editor.getByRole('button', { name: '預覽班表與薪資' });
    expect(previewButton).toHaveClass('btn-primary-action');
    expect(editor.queryByText(/此入口需至少兩位月嫂/)).not.toBeInTheDocument();
    fireEvent.change(editor.getByLabelText('服務日期依據'), { target: { value: command.evidence } });
    fireEvent.change(editor.getByLabelText('更正原因（選填）'), { target: { value: '補登逐日班表' } });
    expect(calendar.getByRole('button', { name: '上一個月' })).toBeEnabled();
    for (const date of serviceDates.slice(0, 11)) {
      const serviceDate = calendar.getByRole('button', { name: new RegExp(`服務日期 ${date}`) });
      expect(serviceDate).toBeEnabled();
      fireEvent.click(serviceDate);
    }
    expect(previewButton).toBeDisabled();
    expect(mocks.attributionPreview).not.toHaveBeenCalled();
    const laterDate = calendar.getByRole('button', { name: /服務日期 2026-09-16/ });
    expect(laterDate).toBeEnabled();
    fireEvent.click(laterDate);
    expect(editor.getByText(/實際結束日將更新為 2026-09-16/)).toBeVisible();
    expect(previewButton).toBeEnabled();
    fireEvent.click(previewButton);

    await editor.findByRole('heading', { name: '核對正式班表日期' });
    expect(mocks.attributionPreview).toHaveBeenCalledWith('CASE-FUTURE', command);
    expect(mocks.attributionApply).not.toHaveBeenCalled();
    expect(editor.getByText(/陳月嫂.*更正後應付 NT\$ 14,400/)).toBeVisible();
    fireEvent.click(editor.getByRole('button', { name: '確認儲存班表與薪資' }));
    expect(await screen.findByText('班表與薪資已更新。')).toBeVisible();
    expect(mocks.attributionApply).toHaveBeenCalledWith('CASE-FUTURE', command, preview, '補登逐日班表', expect.any(String), false);
  });

  it('從名冊深連結加入第二位月嫂選日期，自動計天數並以原回應預覽薪資後確認讀回', async () => {
    await configureHistoricalCalendarDirectory();
    const accounting = completedAccounting();
    const serviceDates = [{ staff_id: 42, service_dates: ['2026-09-03'] }, { staff_id: 43, service_dates: ['2026-09-06'] }];
    const command = { evidence: '依服務簽到紀錄', caregivers: [{ staff_id: 42, actual_service_days: 1 }, { staff_id: 43, actual_service_days: 1 }], service_dates_by_staff: serviceDates };
    const paid = [{ staff_id: 42, paid_ntd: 4500, remaining_payable_ntd: 0, new_recovery_ntd: 179 }];
    const originalPaid = structuredClone(paid);
    const preview = attributionPreview({ official_service_dates: serviceDates,
      client_delta_ntd: 0, subsidy_delta_ntd: 0,
      caregivers: [{ staff_id: 42, actual_service_days: 1, entitlement_ntd: 4321 }, { staff_id: 43, actual_service_days: 1, entitlement_ntd: 5678 }], paid_obligations: paid });
    mocks.attributionPreview.mockResolvedValue(preview);
    mocks.attributionApply.mockImplementation(async () => {
      mocks.accounting.mockResolvedValue({ ...accounting, historical_day_revision: 1, client_finance_version: 3, payroll_version: 3, official_service_dates: serviceDates, assignments: [
        { ...accounting.assignments[0], actual_service_days: 1 },
        { ...accounting.assignments[0], assignment_identity: 'assignment:43', staff_id: 43, staff_name: '林月嫂', actual_service_days: 1 },
      ] });
      return { case_no: 'CASE-FUTURE', resulting_historical_day_revision: 1, resulting_client_finance_version: 3, resulting_payroll_version: 3,
        total_actual_service_days: 2, client_obligation_amount_ntd: 0, staff_obligation_amount_ntd: 9999, preview_fingerprint: preview.preview_fingerprint, accounting_pending: [], replayed: false };
    });
    openCompletedDrawer(accounting);
    await openHistoricalSection();
    const entry = await screen.findByRole('button', { name: '更正排班與薪資' });
    await waitFor(() => expect(entry).toBeEnabled());
    fireEvent.click(entry);
    const editor = screen.getByRole('region', { name: '更正排班與薪資' });
    const alternatives = within(editor).getByText('其他更正方式').closest('details');
    expect(alternatives).not.toHaveAttribute('open');
    expect(within(editor).getByRole('button', { name: /新增月嫂/ })).toBeVisible();
    expect(within(editor).getByText(/已分配 0／全案 2 天 ·/)).toBeVisible();
    expect(within(editor).queryByRole('spinbutton', { name: /服務天數/ })).not.toBeInTheDocument();
    const first = within(editor).getByRole('region', { name: /陳月嫂/ });
    expect(within(first).getByRole('button', { name: /服務日期 2026-09-02/ })).toBeEnabled();
    await waitFor(() => expect(within(editor).getByRole('button', { name: /新增月嫂/ })).toBeEnabled());
    fireEvent.click(within(editor).getByRole('button', { name: /新增月嫂/ }));
    fireEvent.change(within(editor).getByRole('combobox', { name: '選擇月嫂' }), { target: { value: '43' } });
    const second = within(editor).getByRole('region', { name: /林月嫂/ });
    fireEvent.click(within(first).getByRole('button', { name: /服務日期 2026-09-03/ }));
    fireEvent.click(within(second).getByRole('button', { name: /服務日期 2026-09-03/ }));
    expect(within(first).getByRole('button', { name: /服務日期 2026-09-03/ })).toHaveAttribute('aria-pressed', 'false');
    expect(within(editor).getByText(/已分配 1／全案 2 天 ·/)).toBeVisible();
    expect(within(first).getByText('負責 0 日')).toBeVisible();
    expect(within(second).getByText('負責 1 日')).toBeVisible();
    fireEvent.click(within(first).getByRole('button', { name: /服務日期 2026-09-03/ }));
    fireEvent.click(within(second).getByRole('button', { name: /服務日期 2026-09-06/ }));
    expect(within(editor).getByText(/已分配 2／全案 2 天 ·/)).toBeVisible();
    expect(within(first).getByText('負責 1 日')).toBeVisible();
    expect(within(second).getByText('負責 1 日')).toBeVisible();
    fireEvent.change(within(editor).getByLabelText('服務日期依據'), { target: { value: command.evidence } });
    fireEvent.change(within(editor).getByLabelText('更正原因（選填）'), { target: { value: '補登逐日班表' } });
    fireEvent.click(within(editor).getByRole('button', { name: '預覽班表與薪資' }));
    await within(editor).findByRole('heading', { name: '核對正式班表日期' });
    expect(mocks.attributionPreview).toHaveBeenCalledWith('CASE-FUTURE', command);
    expect(mocks.attributionApply).not.toHaveBeenCalled();
    expect(within(editor).getByText(/陳月嫂.*更正後應付 NT\$ 4,321/)).toHaveTextContent('原應付 待核對 · 差額 待核對');
    expect(within(editor).getByText(/林月嫂.*更正後應付 NT\$ 5,678/)).toHaveTextContent('原應付 待核對 · 差額 待核對');
    expect(editor).not.toHaveTextContent('差額 NT$');
    expect(editor).toHaveTextContent('陳月嫂 · 已付 NT$ 4,500 · 待付 NT$ 0 · 本次新增應追回 NT$ 179');
    expect(editor).toHaveTextContent('已付：待核對 · 待付：待核對 · 本次新增應追回：待核對');
    fireEvent.click(within(editor).getByRole('button', { name: '確認儲存班表與薪資' }));
    await screen.findByText('班表與薪資已更新。');
    expect(mocks.attributionApply).toHaveBeenCalledWith('CASE-FUTURE', command, preview, '補登逐日班表', expect.any(String), false);
    expect(mocks.accounting.mock.calls.length).toBeGreaterThan(1);
    expect(preview.paid_obligations).toEqual(originalPaid);
    expect(mocks.restartApply).not.toHaveBeenCalled();
    const reopen = screen.getByRole('button', { name: '更正排班與薪資' });
    await waitFor(() => expect(reopen).toBeEnabled());
    fireEvent.click(reopen);
    const reopened = screen.getByRole('region', { name: '更正排班與薪資' });
    expect(within(within(reopened).getByRole('region', { name: /陳月嫂/ })).getByRole('button', { name: /服務日期 2026-09-03/ })).toHaveAttribute('aria-pressed', 'true');
    expect(within(within(reopened).getByRole('region', { name: /林月嫂/ })).getByRole('button', { name: /服務日期 2026-09-06/ })).toHaveAttribute('aria-pressed', 'true');
  });

  it('只有天數沒有日期從次要入口預覽，返回日期路徑保留原選日', async () => {
    const { editor } = await openHistoricalDateDraft();
    fireEvent.click(within(editor).getByText('其他更正方式'));
    fireEvent.click(within(editor).getByRole('radio', { name: '只有天數、沒有日期' }));
    fireEvent.change(within(editor).getByRole('combobox', { name: '新增月嫂' }), { target: { value: '43' } });
    fireEvent.click(within(editor).getByRole('button', { name: '加入月嫂' }));
    fireEvent.change(within(editor).getByRole('spinbutton', { name: /陳月嫂.*服務天數/ }), { target: { value: '1' } });
    fireEvent.change(within(editor).getByRole('spinbutton', { name: /林月嫂.*服務天數/ }), { target: { value: '1' } });
    mocks.attributionPreview.mockResolvedValue(attributionPreview());
    fireEvent.click(within(editor).getByRole('button', { name: '預覽帳務影響' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    expect(mocks.attributionPreview).toHaveBeenCalledWith('CASE-FUTURE', {
      caregivers: [{ staff_id: 42, actual_service_days: 1 }, { staff_id: 43, actual_service_days: 1 }], evidence: '逐日簽到紀錄',
    });
    expect(mocks.attributionApply).not.toHaveBeenCalled();
    fireEvent.click(within(editor).getByRole('button', { name: '返回編輯' }));
    fireEvent.click(within(editor).getByText('其他更正方式'));
    fireEvent.click(within(editor).getByRole('button', { name: '返回選擇實際排班日期' }));
    expect(within(within(editor).getByRole('region', { name: /陳月嫂/ })).getByRole('button', { name: /服務日期 2026-09-03/ })).toHaveAttribute('aria-pressed', 'true');
    expect(within(within(editor).getByRole('region', { name: /林月嫂/ })).getByRole('button', { name: /服務日期 2026-09-06/ })).toHaveAttribute('aria-pressed', 'true');
    expect(within(editor).getByText(/已分配 2／全案 2 天 ·/)).toBeVisible();
  });

  it('更正實際時段從次要入口預覽，保留原各人天數且不補造日期', async () => {
    await configureHistoricalCalendarDirectory();
    const before = { assignment_identity: 'assignment:42', staff_id: 42, actual_start_date: '2026-09-03', actual_end_date: '2026-09-06',
      service_start_time: '09:00', service_end_time: '16:00', service_hours_per_day: '7', service_end_day_offset: 0 } satisfies HistoricalAttributionPreview['service_facts'][number]['after'];
    const after = { ...before, service_end_time: '17:00', service_hours_per_day: '8' };
    const accounting = completedAccounting();
    openCompletedDrawer({ ...accounting, assignments: [{ ...accounting.assignments[0], actual_service_hours: '14', service_fact: before }] });
    await openHistoricalSection();
    const entry = await screen.findByRole('button', { name: '更正排班與薪資' });
    await waitFor(() => expect(entry).toBeEnabled());
    fireEvent.click(entry);
    const editor = screen.getByRole('region', { name: '更正排班與薪資' });
    fireEvent.click(within(editor).getByText('其他更正方式'));
    fireEvent.click(within(editor).getByRole('radio', { name: '更正實際起訖、服務時段或每日時數' }));
    fireEvent.click(within(editor).getByRole('checkbox', { name: /更正.*的已確認服務事實/ }));
    for (const [label, value] of [['實際開始日', '2026-09-03'], ['實際結束日', '2026-09-06'], ['開始時間', '09:00'], ['結束時間', '17:00'], ['每日時數', '8']]) {
      fireEvent.change(within(editor).getByLabelText(label), { target: { value } });
    }
    fireEvent.change(within(editor).getByLabelText('服務更正依據'), { target: { value: '已簽名服務紀錄' } });
    fireEvent.change(within(editor).getByLabelText('更正原因（選填）'), { target: { value: '更正實際時段' } });
    mocks.attributionPreview.mockResolvedValue(attributionPreview({
      client_delta_ntd: 0, subsidy_delta_ntd: 0,
      service_facts: [{ assignment_identity: 'assignment:42', before, after }],
      caregivers: [{ staff_id: 42, actual_service_days: 2, entitlement_ntd: 4800, previous_entitlement_ntd: 4200, delta_ntd: 600 }],
    }));
    fireEvent.click(within(editor).getByRole('button', { name: '預覽帳務影響' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    expect(mocks.attributionPreview).toHaveBeenCalledWith('CASE-FUTURE', {
      caregivers: [{ staff_id: 42, actual_service_days: 2 }], evidence: '已簽名服務紀錄',
      service_facts: [after],
    });
    expect(editor).toHaveTextContent('原服務事實 2026-09-03 至 2026-09-06，09:00 至 16:00，每日 7 小時');
    expect(editor).toHaveTextContent('更正後應付 NT$ 4,800 · 原應付 NT$ 4,200 · 差額 NT$ 600');
    expect(editor).toHaveTextContent('更正依據：已簽名服務紀錄；更正原因：更正實際時段');
    expect(within(editor).queryByRole('heading', { name: '核對正式班表日期' })).not.toBeInTheDocument();
    expect(mocks.attributionApply).not.toHaveBeenCalled();
  });

  it('正式日期缺可編輯來源時只能核對，不降格為猜日期或天數', async () => {
    const { schedule_period, ...facts } = completedAccounting();
    void schedule_period;
    openCompletedDrawer({ ...facts, official_service_dates: [{ staff_id: 42, service_dates: ['2026-09-03', '2026-09-06'] }] });
    await openHistoricalSection();
    const entry = await screen.findByRole('button', { name: '查看正式班表' });
    await waitFor(() => expect(entry).toBeEnabled());
    fireEvent.click(entry);
    const official = screen.getByRole('region', { name: '正式班表' });
    expect(official).toHaveTextContent('2026-09-03、2026-09-06');
    expect(official).toHaveTextContent('目前缺少可更正的服務期間或時段依據');
    expect(within(official).queryByRole('button')).not.toBeInTheDocument();
    expect(screen.queryByRole('radio', { name: '只有天數、沒有日期' })).not.toBeInTheDocument();
    expect(mocks.attributionPreview).not.toHaveBeenCalled();
    expect(mocks.attributionApply).not.toHaveBeenCalled();
  });

  it('缺原實付來源時顯示未知金額，依正式回執及班表回讀只宣告薪資待核對', async () => {
    const { editor, facts, serviceDates } = await openHistoricalDateDraft();
    const accountingPending = ['historical_attribution_actual_payout_evidence_missing'];
    const preview = attributionPreview({ official_service_dates: serviceDates, accounting_pending: accountingPending,
      caregivers: [{ staff_id: 42, actual_service_days: 1, entitlement_ntd: 4321 }, { staff_id: 43, actual_service_days: 1, entitlement_ntd: null }],
      funding: [{ staff_id: 42, funding_kind: 'client', entitlement_ntd: 4321, settled_ntd: 9876, due_date: null }] });
    mocks.attributionPreview.mockResolvedValue(preview);
    mocks.attributionApply.mockImplementation(async () => {
      mocks.accounting.mockResolvedValue({ ...facts, historical_day_revision: 1, client_finance_version: 3, payroll_version: 3, official_service_dates: serviceDates, accounting_pending: accountingPending });
      return { case_no: 'CASE-FUTURE', resulting_historical_day_revision: 1, resulting_client_finance_version: 3, resulting_payroll_version: 3,
        total_actual_service_days: 2, client_obligation_amount_ntd: 0, staff_obligation_amount_ntd: 9999, preview_fingerprint: preview.preview_fingerprint,
        accounting_pending: accountingPending, replayed: false };
    });
    fireEvent.click(within(editor).getByRole('button', { name: '預覽班表與薪資' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    expect(editor).toHaveTextContent('差額 待核對');
    expect(editor).toHaveTextContent('已付：待核對 · 待付：待核對 · 本次新增應追回：待核對');
    expect(editor).toHaveTextContent('原核銷：待核對');
    expect(editor).toHaveTextContent('原核銷 NT$ 9,876');
    expect(editor).not.toHaveTextContent('已付 NT$ 9,876');
    expect(editor).not.toHaveTextContent('待付 NT$ 0');
    expect(editor).not.toHaveTextContent('本次新增應追回 NT$ 0');
    expect(editor).not.toHaveTextContent('差額 NT$ 0');
    expect(mocks.attributionApply).not.toHaveBeenCalled();
    fireEvent.click(within(editor).getByRole('button', { name: '確認儲存班表與薪資' }));
    expect(await screen.findByText('已存班表，月嫂薪資待核對。')).toBeVisible();
    expect(screen.queryByText('班表與薪資已更新。')).not.toBeInTheDocument();
    expect(mocks.attributionApply).toHaveBeenCalledTimes(1);
  });

  it('正式班表儲存被舊預覽 409 明確拒絕後，保留已選日期並可重新預覽', async () => {
    const { editor, serviceDates } = await openHistoricalDateDraft();
    const earlier = attributionPreview({ official_service_dates: serviceDates });
    const latest = attributionPreview({ official_service_dates: serviceDates, preview_fingerprint: 'b'.repeat(64) });
    mocks.attributionPreview.mockResolvedValueOnce(earlier).mockResolvedValueOnce(latest);
    mocks.attributionApply
      .mockRejectedValueOnce(new ApiHttpError(409, 'historical_attribution_preview_stale', '案件或帳務已變動，請重新預覽。'))
      .mockRejectedValueOnce(new Error('請求逾時，結果待確認'));

    fireEvent.click(within(editor).getByRole('button', { name: '預覽班表與薪資' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    fireEvent.click(within(editor).getByRole('button', { name: '確認儲存班表與薪資' }));
    expect(await within(editor).findByRole('alert')).toHaveTextContent('案件或帳務已變動，請重新預覽。');
    expect(within(editor).queryByRole('button', { name: '以原操作重新確認' })).not.toBeInTheDocument();
    expect(mocks.attributionApply).toHaveBeenCalledTimes(1);

    fireEvent.click(within(editor).getByRole('button', { name: '預覽班表與薪資' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    expect(mocks.attributionPreview.mock.calls[1]).toEqual(mocks.attributionPreview.mock.calls[0]);
    expect(mocks.attributionApply).toHaveBeenCalledTimes(1);
    fireEvent.click(within(editor).getByRole('button', { name: '確認儲存班表與薪資' }));
    await within(editor).findByRole('alert');
    expect(mocks.attributionApply).toHaveBeenCalledTimes(2);
    expect(mocks.attributionApply.mock.calls[1][2]).toBe(latest);
    expect(mocks.attributionApply.mock.calls[1][4]).not.toBe(mocks.attributionApply.mock.calls[0][4]);
  });

  it('確認逾時保留原預覽與原操作鍵，重新確認不重建預覽或改命令', async () => {
    const { editor, serviceDates } = await openHistoricalDateDraft();
    mocks.attributionPreview.mockResolvedValue(attributionPreview({ official_service_dates: serviceDates }));
    mocks.attributionApply.mockRejectedValue(new Error('請求逾時，結果待確認'));
    fireEvent.click(within(editor).getByRole('button', { name: '預覽班表與薪資' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    fireEvent.click(within(editor).getByRole('button', { name: '確認儲存班表與薪資' }));
    await within(editor).findByRole('alert');
    expect(within(editor).queryByRole('button', { name: '返回編輯' })).not.toBeInTheDocument();
    fireEvent.click(within(editor).getByRole('button', { name: '以原操作重新確認' }));
    await waitFor(() => expect(mocks.attributionApply).toHaveBeenCalledTimes(2));
    expect(mocks.attributionApply.mock.calls[1]).toEqual(mocks.attributionApply.mock.calls[0]);
    expect(mocks.attributionPreview).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('班表與薪資已更新。')).not.toBeInTheDocument();
  });

  it('錯案儲存回執保留原預覽與操作鍵，不關閉、不查詢或宣告成功', async () => {
    const { editor, serviceDates } = await openHistoricalDateDraft();
    const preview = attributionPreview({ official_service_dates: serviceDates });
    mocks.attributionPreview.mockResolvedValue(preview);
    mocks.attributionApply.mockResolvedValue({
      case_no: 'CASE-OTHER', resulting_historical_day_revision: 1, resulting_client_finance_version: 3, resulting_payroll_version: 3,
      total_actual_service_days: 2, client_obligation_amount_ntd: 0, staff_obligation_amount_ntd: 9999,
      preview_fingerprint: preview.preview_fingerprint, accounting_pending: [], replayed: false,
    });
    fireEvent.click(within(editor).getByRole('button', { name: '預覽班表與薪資' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    const readsBeforeApply = mocks.accounting.mock.calls.length;
    fireEvent.click(within(editor).getByRole('button', { name: '確認儲存班表與薪資' }));
    expect(await within(editor).findByRole('alert')).toHaveTextContent('案件回執與本案不符，請以原操作重新確認。');
    expect(editor).toBeVisible();
    expect(within(editor).queryByRole('button', { name: '返回編輯' })).not.toBeInTheDocument();
    fireEvent.click(within(editor).getByRole('button', { name: '以原操作重新確認' }));
    await waitFor(() => expect(mocks.attributionApply).toHaveBeenCalledTimes(2));
    expect(mocks.attributionApply.mock.calls[1]).toEqual(mocks.attributionApply.mock.calls[0]);
    expect(mocks.attributionPreview).toHaveBeenCalledTimes(1);
    expect(mocks.accounting).toHaveBeenCalledTimes(readsBeforeApply);
    expect(screen.queryByText('班表與薪資已更新。')).not.toBeInTheDocument();
    expect(screen.queryByText('已收到儲存回執，班表讀回待確認。')).not.toBeInTheDocument();
  });

  it('日期儲存回執後正式班表讀回失敗只顯示待確認，不宣告完整成功', async () => {
    const { editor, serviceDates } = await openHistoricalDateDraft();
    const preview = attributionPreview({ official_service_dates: serviceDates });
    mocks.attributionPreview.mockResolvedValue(preview);
    mocks.attributionApply.mockImplementation(async () => {
      mocks.accounting.mockRejectedValue(new Error('正式班表讀回失敗'));
      return { case_no: 'CASE-FUTURE', resulting_historical_day_revision: 1, resulting_client_finance_version: 3, resulting_payroll_version: 3,
        total_actual_service_days: 2, client_obligation_amount_ntd: 0, staff_obligation_amount_ntd: 9999, preview_fingerprint: preview.preview_fingerprint,
        accounting_pending: [], replayed: false };
    });
    fireEvent.click(within(editor).getByRole('button', { name: '預覽班表與薪資' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    fireEvent.click(within(editor).getByRole('button', { name: '確認儲存班表與薪資' }));
    expect(await screen.findByText('已收到儲存回執，班表讀回待確認。')).toBeVisible();
    expect(screen.queryByText('班表與薪資已更新。')).not.toBeInTheDocument();
    expect(mocks.attributionApply).toHaveBeenCalledTimes(1);
  });

  it('只有天數更正取得回執但服務資料讀回失敗時不宣告薪資成功', async () => {
    const { editor } = await openHistoricalDateDraft();
    fireEvent.click(within(editor).getByText('其他更正方式'));
    fireEvent.click(within(editor).getByRole('radio', { name: '只有天數、沒有日期' }));
    fireEvent.change(within(editor).getByRole('combobox', { name: '新增月嫂' }), { target: { value: '43' } });
    fireEvent.click(within(editor).getByRole('button', { name: '加入月嫂' }));
    fireEvent.change(within(editor).getByRole('spinbutton', { name: /陳月嫂.*服務天數/ }), { target: { value: '1' } });
    fireEvent.change(within(editor).getByRole('spinbutton', { name: /林月嫂.*服務天數/ }), { target: { value: '1' } });
    const preview = attributionPreview();
    mocks.attributionPreview.mockResolvedValue(preview);
    mocks.attributionApply.mockImplementation(async () => {
      mocks.accounting.mockRejectedValue(new Error('服務資料讀回失敗'));
      return { case_no: 'CASE-FUTURE', resulting_historical_day_revision: 1, resulting_client_finance_version: 3, resulting_payroll_version: 3,
        total_actual_service_days: 2, client_obligation_amount_ntd: 0, staff_obligation_amount_ntd: 9999, preview_fingerprint: preview.preview_fingerprint,
        accounting_pending: [], replayed: false };
    });
    fireEvent.click(within(editor).getByRole('button', { name: '預覽帳務影響' }));
    await within(editor).findByRole('heading', { name: '核對月嫂應付' });
    fireEvent.click(within(editor).getByRole('button', { name: '確認更正' }));
    expect(await screen.findByText('已收到儲存回執，服務資料讀回待確認。')).toBeVisible();
    expect(screen.queryByText('服務資料與薪資已更新。')).not.toBeInTheDocument();
    expect(mocks.attributionApply).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['historical_client_payment_terms_missing', '本案缺少客戶付款條款，請先核對個案計價。'],
    ['historical_payroll_rate_policy_missing', '本案缺少月嫂薪資費率，請先核對月嫂計薪費率。'],
  ])('shows the completed historical accounting owner blocker %s without hiding the case', async (blocker, message) => {
    const lifecycleStatus = '歷史訂單－服務完成';
    mocks.detail.mockResolvedValue(orderDetail(lifecycleStatus));
    mocks.core.mockResolvedValue({ items: [timeline(lifecycleStatus)] });
    mocks.accounting.mockRejectedValue(new ApiHttpError(409, blocker, '歷史服務帳務缺少正式計價前置資料。'));
    window.history.replaceState(null, '', '#order-workbench-v2?case=CASE-FUTURE&work=service&from=clients');
    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="historical" onClose={vi.fn()} />);
    await screen.findByRole('heading', { name: '服務完工' });
    await openHistoricalSection();
    const evidence = screen.getByRole('heading', { name: '歷史服務資料' }).closest('section')!;
    const alert = await within(evidence).findByRole('alert');
    expect(alert.textContent).toBe(`歷史帳務資料暫時無法取得：${message}`);
    expect(screen.getByRole('region', { name: '案件 CASE-FUTURE' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '更正排班與薪資' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '調整各月嫂服務天數' })).not.toBeInTheDocument();
    expect(screen.queryByText(/historical_order_not_found/)).not.toBeInTheDocument();
    expect(mocks.accounting).toHaveBeenCalledWith('CASE-FUTURE');
  });

  it('mounts the existing replacement workflow only after the explicit business entry is selected', async () => {
    mocks.matchingPlan.mockResolvedValue({
      planId: 51, status: 'proposed', activeLockId: null, planVersion: 1,
      segments: [{ segmentId: 71, sequence: 1, staffId: 42, assignedStartDate: '2026-09-03', assignedEndDate: '2026-09-22' }],
    });
    mocks.matchingContact.mockResolvedValue({
      plan: { id: 51, case_no: 'CASE-FUTURE', status: 'proposed', communication_version: 4, is_active: 1 },
      segments: [{ segment_id: 71, staff_id: 42, staff_name: '陳月嫂', willingness: 'willing' }],
      all_willing: true, customer_decision: 'accepted', customer_profiles_status: null, customer_profiles_manual_confirmation: null,
    });
    mocks.matchingPreview.mockResolvedValue({
      case_no: 'CASE-FUTURE', plan_id: 51, expected_version: 4,
      order_information_1_ready: true, order_information_2_ready: true, weekly_service_ready: true,
      weekly_service_row_count: 1,
      special_leave_reminders: [],
      order_information_1: [{ segment_id: 71, staff_id: 42, staff_name: '陳月嫂', text: '訂單資訊－1',
        line_sections: [{ title: '服務安排', rows: [['約定開始日', '2026-09-03']] }] }],
      order_information_2: [{ segment_id: 71, staff_id: 42, staff_name: '陳月嫂', text: '訂單資訊－2',
        line_sections: [{ title: '照護需求', rows: [['每日服務時數', '9 小時']] }] }],
      weekly_service_rows: [{ serial_number: 1, staff_name: '陳月嫂', week_start_date: '2026-09-03', week_end_date: '2026-09-09', service_hours_per_day: 9, weekly_work_days: 5, weekly_hours: 45, special_leave_text: '' }],
      caregiver_web_profiles: [{ staff_id: 42, staff_name: '陳月嫂', admin_preview_url: '/api/v1/admin/staff-web-profile/42/preview' }],
      blockers: [], send_allowed: true,
    } satisfies CustomerConfirmationPreview);
    mocks.candidatePool.mockResolvedValue({
      case_no: 'CASE-FUTURE', candidates: [{
        id: 2, staff_id: 43, staff_name: '候選月嫂乙', status: 'active', willingness: 'willing',
        service_start_date: '2026-09-03', service_end_date: '2026-09-22', information: {},
      }],
    });
    mocks.detail.mockResolvedValue(orderDetail('訂單成立'));
    mocks.core.mockResolvedValue({
      items: [{
        ...timeline(), branch_type: 'normal', lifecycle_status: '訂單成立',
        current_core_stage_code: 'confirmed_service_dates', current_core_stage_ordinal: 9,
        historical_current_owner_stage_code: null, historical_current_owner_stage_ordinal: null,
        core_stages: CORE_STAGE_CODES.map((code, index) => ({
          ...stage(code, index), owner: `owner-${code}`, warnings: [],
          source: { owner: `owner-${code}`, identity: `${code}:CASE-FUTURE`, version: 12 },
        })),
      }],
      stage_counts: Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, code === 'confirmed_service_dates' ? 1 : 0])),
      substatus_counts: {}, next_cursor: null, etag: 'b'.repeat(64),
    });
    mocks.rematchPreview.mockResolvedValue({
      case_no: 'CASE-FUTURE', order_version: 12, fingerprint: 'e'.repeat(64), signed_document_count: 2,
    });
    render(<OrderWorkbenchV2Drawer caseNo="CASE-FUTURE" branchType="normal" onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    const entry = await screen.findByRole('button', { name: '服務前更換月嫂 →' });
    await waitFor(() => expect(entry).toBeEnabled());
    expect(mocks.rematchPreview).not.toHaveBeenCalled();
    fireEvent.click(entry);
    expect(await screen.findByRole('heading', { name: '尋找月嫂與詢問意願' })).toBeInTheDocument();
    const dialog = await screen.findByRole('dialog', { name: '服務前更換月嫂' });
    expect(await within(dialog).findByRole('button', { name: '確認換人' })).toBeEnabled();
    expect(within(dialog).getByText(/永久刪除原輪次的 2 份簽回文件/)).toBeInTheDocument();
    expect(mocks.rematchPreview).toHaveBeenCalledWith('CASE-FUTURE', expect.any(AbortSignal));
    expect(mocks.rematchApply).not.toHaveBeenCalled();
  });
});
