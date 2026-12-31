/**
 * File: order_workbench_v2.test.tsx
 * Description: 驗證待辦看板十三階段 projection 與三軌案件受理統計呈現。
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  CORE_STAGE_CODES,
  CoreStageProjectionSchema,
  SUBSTATUS_BY_STAGE_STATUS,
  substatusCodesForStage,
  type CoreStageBranchType,
  type CoreStageCode,
  type CoreStageStatus,
  type CoreStageSubstatusCode,
} from '../../../../../../../api/orders/order_core_stage_projection_schemas';
import type { OrderCoreStageProjectionQueryParams } from '../../../../../../../api/orders/order_core_stage_projection_client';
import { OrderWorkbenchV2Page } from '../../../../../../../pages/OrderWorkbenchV2Page';
import { loadCurrentImportFieldIssuesForCases } from '../../../../../../../api/case_import/import_field_issues';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { transport } from '../../../../../../../api/shared/transport';
import { caseStatisticsQueryClient } from '../../../../../../../api/reports/weekly_operations_report_query_client';
import { WorkbenchCaseStatistics } from '../../../../../../../components/WorkbenchCaseStatistics';
import type { CaseStatisticsData } from '../../../../../../../api/reports/weekly_operations_report_schemas';

function statisticsResult(year: number, quarter: number | null, month: number | null): CaseStatisticsData {
  const startMonth = month ?? (quarter ? (quarter - 1) * 3 + 1 : 1);
  const endMonth = month ?? (quarter ? quarter * 3 : 12);
  const count = month ?? quarter ?? 12;
  return {
    year, quarter, month,
    start_date: `${year}-${String(startMonth).padStart(2, '0')}-01`,
    end_date: `${year}-${String(endMonth).padStart(2, '0')}-${new Date(year, endMonth, 0).getDate()}`,
    case_category: 'subsidy', timezone: 'Asia/Taipei', available_years: [2026, 2025, 2024], annual_application_count: 12,
    generated_at: '2026-10-13T12:00:00+08:00',
    summary: {
      application_count: count, general_eligible_count: count, general_ineligible_count: 0,
      subsidized_eligible_count: 0, subsidized_ineligible_count: 0,
      indigenous_eligible_count: 0, indigenous_ineligible_count: 0,
      order_established_count: 0, negotiating_count: 0, cancelled_count: 0, review_rejected_count: 0,
      order_status_counts: { '待補件': count, '洽談中': 0, '訂單成立': 0, '服務中': 0, '訂單完成': 0, '訂單取消': 0 },
      unclassified_qualification_count: 0, other_status_count: 0,
    },
  };
}

const clientMocks = vi.hoisted(() => ({
  getCoreStageTimelines: vi.fn(),
  loadSummaries: vi.fn(),
}));

vi.mock('../../../../../../../api/orders/order_core_stage_projection_client', () => ({
  orderCoreStageProjectionClient: {
    getCoreStageTimelines: clientMocks.getCoreStageTimelines,
  },
}));

vi.mock('../../../../../../../api/orders/order_query_client', () => ({
  loadAllOrderSummaries: clientMocks.loadSummaries,
  ordersQueryClient: { getOrderSummaries: vi.fn() },
}));

vi.mock(import('../../../../../../../api/case_import/import_field_issues'), async (original) => ({
  ...await original(),
  loadCurrentImportFieldIssuesForCases: vi.fn(),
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

function coreStage(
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
    source: { owner: `source-${code}`, identity: `${code}:${caseNo}`, version: 1 },
    occurred_at: null,
    blockers,
    warnings,
    available_read_actions: [],
    availability_reason: status === 'unavailable' ? `${code}_missing` : null,
  };
}

function timeline(
  caseNo: string,
  currentCode: CoreStageCode | null,
  currentStatus: CoreStageStatus = 'in_progress',
  options: {
    lifecycle?: string;
    branch?: CoreStageBranchType;
    blockers?: readonly { code: string; message: string }[];
    warnings?: readonly { code: string; message: string }[];
  } = {},
) {
  const lifecycle = options.lifecycle ?? '服務中';
  const branch = options.branch ?? 'normal';
  const stages = CORE_STAGE_CODES.map((code) => coreStage(
    code,
    code === currentCode ? currentStatus : 'completed',
    caseNo,
    code === currentCode ? options.blockers : [],
    code === currentCode ? options.warnings : [],
  ));
  return {
    case_no: caseNo,
    base_revision: 1,
    lifecycle_status: lifecycle,
    branch_type: branch,
    current_core_stage_code: currentCode,
    current_core_stage_ordinal: currentCode === null ? null : CORE_STAGE_CODES.indexOf(currentCode) + 1,
    core_stages: stages,
    source_projection_digest: 'a'.repeat(64),
  };
}

function stageCounts(overrides: Partial<Record<CoreStageCode, number>> = {}) {
  return Object.fromEntries(
    CORE_STAGE_CODES.map((code) => [code, overrides[code] ?? 0]),
  );
}

function substatusCounts(
  stage: CoreStageCode | undefined,
  overrides: Partial<Record<CoreStageSubstatusCode, number>> = {},
) {
  if (stage === undefined) return {};
  return Object.fromEntries(
    substatusCodesForStage(stage).map((code) => [code, overrides[code] ?? 0]),
  );
}

function corePage(
  items: unknown[],
  options: {
    selectedStage?: CoreStageCode;
    stageCounts?: Partial<Record<CoreStageCode, number>>;
    substatusCounts?: Partial<Record<CoreStageSubstatusCode, number>>;
    nextCursor?: string | null;
  } = {},
) {
  return {
    items,
    stage_counts: stageCounts(options.stageCounts),
    substatus_counts: substatusCounts(options.selectedStage, options.substatusCounts),
    next_cursor: options.nextCursor ?? null,
    etag: 'b'.repeat(64),
  };
}

function orderSummary(
  caseNo: string,
  clientName: string,
  staffName: string | null,
  startDate: string,
  endDate: string,
) {
  return {
    case_no: caseNo,
    client_name: clientName,
    order_status: '服務中',
    staff_name: staffName,
    identity_status: '一般市民',
    start_date: startDate,
    end_date: endDate,
    actual_start_date: null,
    actual_end_date: null,
    service_days: 20,
    total_employer_self_pay_payable: 12000,
  };
}

function openStatistics(open = true) {
  const details = screen.getByText('案件受理統計', { selector: 'summary' }).closest('details');
  if (!(details instanceof HTMLDetailsElement)) throw new Error('找不到案件受理統計折疊區');
  details.open = open;
  fireEvent(details, new Event('toggle'));
}

function summaryPage(items: unknown[]) {
  return { items, next_cursor: null, etag: 'c'.repeat(64) };
}

function cardFor(caseNo: string): HTMLElement {
  const card = screen.getByText(caseNo).closest('tr');
  if (!(card instanceof HTMLElement)) throw new Error(`找不到 ${caseNo} 案件列`);
  return card;
}

function formalServicePage(substatus?: CoreStageSubstatusCode) {
  const planned = ['CASE-PLAN-1', 'CASE-PLAN-2', 'CASE-PLAN-3'].map((caseNo) =>
    timeline(caseNo, 'formal_service', 'not_started', { lifecycle: '訂單成立' }));
  const active = [
    timeline('CASE-ACTIVE-1', 'formal_service'),
    timeline('CASE-ACTIVE-2', 'formal_service', 'in_progress', { lifecycle: '歷史訂單－服務中', branch: 'historical' }),
    timeline('CASE-ACTIVE-3', 'formal_service'),
    timeline('CASE-ACTIVE-4', 'formal_service'),
  ];
  const all = [...active, ...planned];
  const items = substatus === 'waiting_to_start'
    ? planned
    : substatus === 'service_in_progress'
      ? active
      : all;
  return corePage(items, {
    selectedStage: 'formal_service',
    stageCounts: { formal_service: 7, intake_validation: 2 },
    substatusCounts: { waiting_to_start: 3, service_in_progress: 4 },
  });
}

describe('待辦看板 Beta 正式十三階段 contract', () => {
  let originalUrl: string;

  it('接受已完成但訂金未付的人工放行正式子狀態', () => {
    const stage = coreStage('deposit_settlement', 'completed', 'CASE-OVERRIDE');

    expect(CoreStageProjectionSchema.parse({
      ...stage,
      substatus_code: 'deposit_unpaid_override',
      warnings: [{ code: 'deposit_unpaid_override_active', message: '定金仍未付款，已由管理員人工放行。' }],
    }).substatus_code).toBe('deposit_unpaid_override');
    expect(substatusCodesForStage('deposit_settlement')).toContain('deposit_unpaid_override');
    expect(substatusCodesForStage('deposit_settlement')).toHaveLength(6);
    expect(substatusCodesForStage('confirmed_service_dates')).toEqual([
      'date_confirmation_pending',
      'date_confirmation_in_progress',
      'date_confirmation_blocked',
      'date_confirmed',
      'date_confirmation_unavailable',
    ]);
  });

  beforeEach(() => {
    originalUrl = window.location.href;
    window.history.replaceState(null, '', '#order-workbench-v2');
    vi.spyOn(caseStatisticsQueryClient, 'query').mockReset().mockImplementation(async (year, quarter, month) => statisticsResult(year, quarter, month));
    vi.mocked(loadCurrentImportFieldIssuesForCases).mockReset().mockResolvedValue([]);
    clientMocks.getCoreStageTimelines.mockReset();
    clientMocks.loadSummaries.mockReset();
    clientMocks.loadSummaries.mockResolvedValue(summaryPage([]));
  });

  afterEach(() => {
    window.history.replaceState(null, '', originalUrl);
    vi.restoreAllMocks();
  });

  it('顯示住宅型態問題並直接導向名冊，保留其他案件提示', async () => {
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([
      timeline('CASE-DATES', 'intake_validation', 'in_progress', {
        lifecycle: '待補件', blockers: [{ code: 'orders_terms_missing', message: '缺少欄位：服務開始日。' }],
      }),
      timeline('CASE-RESIDENCE', 'intake_validation', 'in_progress', { lifecycle: '待補件' }),
    ]));
    vi.mocked(loadCurrentImportFieldIssuesForCases).mockResolvedValue([
      { case_no: 'CASE-RESIDENCE', issues: [{ source: 'hcm', owner: 'client_profile', field: 'residence_type', source_field: '居住型態', code: 'invalid', message: '請確認居住型態' }] },
    ]);

    render(<OrderWorkbenchV2Page />);

    await screen.findByText('居住型態');
    const residence = cardFor('CASE-RESIDENCE');
    expect(within(residence).getByText('進件欄位待修正')).toBeInTheDocument();
    expect(within(residence).queryByText('手機')).not.toBeInTheDocument();
    expect(within(cardFor('CASE-DATES')).getByText('缺少欄位：服務開始日。')).toBeInTheDocument();
    expect(within(cardFor('CASE-DATES')).queryByText('阻塞 · 進件與資料完整性驗證')).not.toBeInTheDocument();
    expect(within(cardFor('CASE-DATES')).queryByText('居住型態')).not.toBeInTheDocument();
    fireEvent.click(within(residence).getByRole('button', { name: /開啟案件/ }));
    expect(window.location.hash).toBe('#clients?case=CASE-RESIDENCE&field=residence_type&from=workbench');
  });

  it('進件問題續頁失敗時顯示讀取失敗，不以部分清單聲稱問題已完整取得', async () => {
    window.history.replaceState(null, '', '#clients?case=CASE-RESIDENCE');
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([
      timeline('CASE-OTHER', 'intake_validation', 'in_progress', { lifecycle: '待補件' }),
      timeline('CASE-RESIDENCE', 'intake_validation', 'in_progress', { lifecycle: '待補件' }),
    ]));
    const actual = await vi.importActual<typeof import('../../../../../../../api/case_import/import_field_issues')>(
      '../../../../../../../api/case_import/import_field_issues',
    );
    vi.mocked(loadCurrentImportFieldIssuesForCases).mockImplementation(actual.loadCurrentImportFieldIssuesForCases);
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('intake-test-token');
    const getCurrentIssues = vi.spyOn(transport, 'get')
      .mockResolvedValueOnce({
        data: {
          items: [{
            case_no: 'CASE-RESIDENCE',
            issues: [{ source: 'hcm', owner: 'client_profile', field: 'phone', source_field: '手機', code: 'invalid', message: '請確認手機' }],
          }],
          next_page: 2,
        },
      })
      .mockRejectedValueOnce(new Error('issue page unavailable'));

    render(<OrderWorkbenchV2Page />);

    await screen.findByText('CASE-RESIDENCE');
    const residence = within(cardFor('CASE-RESIDENCE'));
    expect(await residence.findByText('原始進件欄位問題讀取失敗，請重新讀取案件。')).toBeInTheDocument();
    expect(residence.queryByText('手機')).not.toBeInTheDocument();
    expect(getCurrentIssues.mock.calls.map(([, options]) => options?.params?.page)).toEqual([1, 2]);
    expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(1);
  });

  it('案件列只在目前待辦是客戶結算時顯示未結清提醒', async () => {
    const settlementNotice = {
      code: 'client_settlement_not_complete',
      message: '本案有客戶款項尚未結清',
    };
    const current = timeline('CASE-CURRENT-NOTICE', 'confirmed_service_dates');
    const withFutureSettlementBlocker = {
      ...current,
      core_stages: current.core_stages.map((stage) => stage.code === 'client_settlement'
        ? {
            ...stage,
            status: 'blocked' as const,
            substatus_code: SUBSTATUS_BY_STAGE_STATUS.client_settlement.blocked,
            blockers: [settlementNotice],
          }
        : stage),
    };
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([
      withFutureSettlementBlocker,
      timeline('CASE-SETTLEMENT', 'client_settlement', 'blocked', { blockers: [settlementNotice] }),
    ], {
      stageCounts: { confirmed_service_dates: 1, client_settlement: 1 },
    }));

    render(<OrderWorkbenchV2Page />);

    await screen.findByText('CASE-CURRENT-NOTICE');
    expect(screen.queryByText('待處理訂單異動申請')).not.toBeInTheDocument();
    const card = cardFor('CASE-CURRENT-NOTICE');
    expect(within(card).getByTitle('服務日期確認')).toBeInTheDocument();
    expect(within(card).queryByText(settlementNotice.message)).not.toBeInTheDocument();
    expect(within(card).queryByText(/阻塞 · 客戶端結算/)).not.toBeInTheDocument();
    expect(within(cardFor('CASE-SETTLEMENT')).getByText('客戶款項未結')).toBeInTheDocument();
    expect(within(cardFor('CASE-SETTLEMENT')).getByText(settlementNotice.message)).toBeInTheDocument();
  });

  it('客戶退款待出款保留第12階段、副標、具名提醒及前端契約', async () => {
    const notice = { code: 'client_refund_pending', message: '本案有客戶退款待出款' };
    const row = timeline('CASE-REFUND-PENDING', 'client_settlement', 'blocked', { blockers: [notice] });
    const updated = { ...row, core_stages: row.core_stages.map(stage => stage.code === 'client_settlement'
      ? { ...stage, substatus_code: 'client_refund_pending' } : stage) };
    const client = updated.core_stages[11];
    expect(CoreStageProjectionSchema.parse(client).substatus_code).toBe('client_refund_pending');
    expect(substatusCodesForStage('client_settlement')).toContain('client_refund_pending');
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([updated], { stageCounts: { client_settlement: 1 } }));
    render(<OrderWorkbenchV2Page />);
    await screen.findByText('CASE-REFUND-PENDING');
    const card = within(cardFor('CASE-REFUND-PENDING'));
    expect(card.getByText('客戶退款待出款')).toBeInTheDocument();
    expect(card.getByText(notice.message)).toBeInTheDocument();
    expect(card.queryByText('客戶款項未結')).not.toBeInTheDocument();
    expect(card.queryByText('本案有客戶款項尚未結清')).not.toBeInTheDocument();
  });

  it('移除阻塞篩選，搜尋清除後保留所有案件與清單阻塞原因', async () => {
    clientMocks.loadSummaries.mockResolvedValue(summaryPage([]));
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([
      timeline('CASE-BLOCKED', 'matching_pool', 'blocked', { blockers: [{ code: 'needs_data', message: '資料待補' }] }),
      timeline('CASE-OPEN', 'matching_pool'),
    ], { stageCounts: { matching_pool: 2 } }));
    render(<OrderWorkbenchV2Page />);
    await screen.findByText('CASE-OPEN');
    const count = document.querySelector('.order-v2-result-count')!;
    fireEvent.change(screen.getByRole('textbox', { name: '搜尋案件編號或姓名' }), { target: { value: 'CASE-OPEN' } });
    expect(count).toHaveTextContent('顯示 1／ 2 筆');
    fireEvent.click(screen.getByRole('button', { name: '清除篩選' }));
    expect(screen.getByText('CASE-OPEN')).toBeInTheDocument();
    expect(count).toHaveTextContent('顯示 2／ 2 筆');
    expect(screen.getByText('CASE-BLOCKED')).toBeInTheDocument();
    expect(within(cardFor('CASE-BLOCKED')).getByText('資料待補')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /有阻塞/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '全部案件' })).not.toBeInTheDocument();
    expect(screen.getByRole('row', { name: '開啟案件 CASE-OPEN 案件處理' })).toBe(cardFor('CASE-OPEN'));
    expect(screen.getByRole('table', { name: '待辦案件清單' })).toBeInTheDocument();
    expect(within(cardFor('CASE-OPEN')).getByRole('button', { name: '開啟案件 CASE-OPEN 案件處理' })).toBeEnabled();
    expect(screen.queryByLabelText('案件顯示方式')).not.toBeInTheDocument();
  });

  it('姓名摘要讀取前保留案號搜尋，正式摘要完成後才判定查無案件', async () => {
    let publishSummaries!: (page: ReturnType<typeof summaryPage>) => void;
    clientMocks.loadSummaries.mockReturnValue(new Promise(resolve => { publishSummaries = resolve; }));
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([
      timeline('CASE-PENDING-NAME', 'formal_service'),
    ], { stageCounts: { formal_service: 1 } }));
    render(<OrderWorkbenchV2Page />);

    await screen.findByText('CASE-PENDING-NAME');
    expect(cardFor('CASE-PENDING-NAME')).toHaveTextContent('摘要載入中');
    const search = screen.getByRole('textbox', { name: '搜尋案件編號或姓名' });
    fireEvent.change(search, { target: { value: 'CASE-PENDING' } });
    expect(cardFor('CASE-PENDING-NAME')).toBeInTheDocument();
    fireEvent.change(search, { target: { value: '陳小芳' } });
    expect(screen.getByText(/姓名搜尋尚無法比對，目前只比對案件編號/)).toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的案件。')).not.toBeInTheDocument();

    await act(async () => publishSummaries(summaryPage([
      orderSummary('CASE-PENDING-NAME', '陳小芳', null, '2026-10-01', '2026-10-20'),
    ])));
    expect(cardFor('CASE-PENDING-NAME')).toHaveTextContent('陳小芳');
    expect(screen.queryByText(/姓名搜尋尚無法比對/)).not.toBeInTheDocument();
    fireEvent.change(search, { target: { value: '查無此人' } });
    expect(screen.getByText('目前沒有符合條件的案件。')).toBeInTheDocument();
  });

  it('保留正式階段總數與案件摘要，不再提供已移除的小狀態篩選', async () => {
    clientMocks.loadSummaries.mockResolvedValue(summaryPage([
      {
        ...orderSummary('CASE-PLAN-1', '林小芳', '歷史月嫂', '2026-10-01', '2026-10-20'),
        order_status: '訂單成立',
        staff_display_label: 'A001 歷史月嫂',
        scheduled_staff_display_label: null,
        recommended_staff_display_label: null,
      },
      {
        ...orderSummary('CASE-PLAN-2', '已排班待開工客戶', null, '2026-10-01', '2026-10-20'),
        order_status: '訂單成立',
        scheduled_staff_display_label: 'A005 已排班月嫂',
        recommended_staff_display_label: null,
      },
      {
        ...orderSummary('CASE-ACTIVE-1', '王小明', '歷史月嫂', '2026-09-01', '2026-09-20'),
        staff_display_label: 'A001 歷史月嫂',
        scheduled_staff_display_label: 'A005 已排班月嫂',
        recommended_staff_display_label: 'A010 陳月嫂、A020 林月嫂',
      },
      {
        ...orderSummary('CASE-ACTIVE-2', '歷史案件客戶', '歷史月嫂', '2026-09-01', '2026-09-20'),
        order_status: '歷史訂單－服務中',
        staff_display_label: 'A001 歷史月嫂',
        scheduled_staff_display_label: null,
        recommended_staff_display_label: null,
      },
      {
        ...orderSummary('CASE-ACTIVE-3', '已推薦案件客戶', null, '2026-09-01', '2026-09-20'),
        recommended_staff_display_label: 'A010 陳月嫂、A020 林月嫂',
      },
    ]));
    clientMocks.getCoreStageTimelines.mockImplementation(async (params: OrderCoreStageProjectionQueryParams) => {
      if (params.stage === 'formal_service') return formalServicePage();
      const serviceItems = formalServicePage().items;
      return corePage([
        ...serviceItems.slice(0, 4),
        timeline('CASE-INTAKE', 'intake_validation', 'not_started'),
        ...serviceItems.slice(4),
      ], { stageCounts: { intake_validation: 2, formal_service: 7 } });
    });

    render(<OrderWorkbenchV2Page />);
    expect(screen.queryByRole('checkbox', { name: '只看阻塞' })).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: '只看提醒' })).not.toBeInTheDocument();

    await waitFor(() => expect(screen.getByRole('button', { name: /10 服務中 7/ })).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /10 服務中 7/ }));

    await screen.findByText('CASE-ACTIVE-1');
    expect(screen.queryByRole('button', { name: /待開工 3/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /服務進行中 4/ })).not.toBeInTheDocument();

    await waitFor(() => {
      expect(within(cardFor('CASE-ACTIVE-1')).getByText('王小明')).toBeInTheDocument();
      expect(within(cardFor('CASE-ACTIVE-1')).getByText('A005 已排班月嫂')).toBeInTheDocument();
      expect(within(cardFor('CASE-ACTIVE-2')).getByText('A001 歷史月嫂')).toBeInTheDocument();
      expect(within(cardFor('CASE-ACTIVE-3')).getByText('A010 陳月嫂、A020 林月嫂')).toBeInTheDocument();
      expect(within(cardFor('CASE-PLAN-1')).getByText('尚無有效推薦方案')).toBeInTheDocument();
      expect(within(cardFor('CASE-PLAN-1')).queryByText('A005 已排班月嫂')).not.toBeInTheDocument();
      expect(within(cardFor('CASE-PLAN-2')).getByText('A005 已排班月嫂')).toBeInTheDocument();
    });

    const coreCalls = clientMocks.getCoreStageTimelines.mock.calls.length;
    const intakeCalls = vi.mocked(loadCurrentImportFieldIssuesForCases).mock.calls.length;
    expect(coreCalls).toBe(1);
    expect(screen.queryByText('CASE-INTAKE')).not.toBeInTheDocument();
    expect(within(cardFor('CASE-ACTIVE-1')).getByRole('button', { name: /處理/ })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: /1 進件 2/ }));
    expect(screen.getByText('CASE-INTAKE')).toBeInTheDocument();
    expect(screen.queryByText('CASE-ACTIVE-1')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '全部進行中' }));
    expect(screen.getByText('CASE-ACTIVE-1')).toBeInTheDocument();
    expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(coreCalls);
    expect(loadCurrentImportFieldIssuesForCases).toHaveBeenCalledTimes(intakeCalls);
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));
    await waitFor(() => expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(coreCalls + 1));
    await waitFor(() => expect(loadCurrentImportFieldIssuesForCases).toHaveBeenCalledTimes(intakeCalls + 1));

  });

  it('客戶尚未確認時顯示現行推薦人選，重新整理後顯示替換方案', async () => {
    const summary = orderSummary('CASE-RECOMMEND', '林小芳', null, '2026-12-10', '2026-12-29');
    clientMocks.loadSummaries
      .mockResolvedValueOnce(summaryPage([{ ...summary, recommended_staff_display_label: 'A010 陳月嫂' }]))
      .mockResolvedValue(summaryPage([{ ...summary, recommended_staff_display_label: 'A020 林月嫂' }]));
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([
      timeline('CASE-RECOMMEND', 'formal_recommendation', 'not_started', { lifecycle: '洽談中' }),
    ], { stageCounts: { formal_recommendation: 1 } }));

    render(<OrderWorkbenchV2Page />);

    expect(await screen.findByText('A010 陳月嫂')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));
    expect(await screen.findByText('A020 林月嫂')).toBeInTheDocument();
    expect(screen.queryByText('A010 陳月嫂')).not.toBeInTheDocument();
  });

  it('先載入案件、首次展開才查兩類統計，收合重開不重查', async () => {
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([]));
    render(<OrderWorkbenchV2Page />);
    await waitFor(() => expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(1));
    expect(caseStatisticsQueryClient.query).not.toHaveBeenCalled();
    openStatistics();
    await waitFor(() => expect(caseStatisticsQueryClient.query).toHaveBeenCalledTimes(2));
    expect(vi.mocked(caseStatisticsQueryClient.query).mock.calls.map(call => call[3]?.caseCategory))
      .toEqual(['subsidy', 'non_citizen']);
    openStatistics(false);
    openStatistics();
    expect(caseStatisticsQueryClient.query).toHaveBeenCalledTimes(2);
  });

  it('只讀看板回傳案號，已完工待出款案仍可用客戶姓名搜尋', async () => {
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([
      timeline('CASE-DUE', 'staff_payout', 'in_progress', { lifecycle: '訂單完成' }),
    ], { stageCounts: { staff_payout: 1 } }));
    clientMocks.loadSummaries.mockResolvedValue(summaryPage([{
      ...orderSummary('CASE-DUE', '尚待出款的客戶', '王月嫂', '2026-08-01', '2026-08-20'),
      order_status: '訂單完成',
      scheduled_staff_display_label: 'A003 王月嫂',
    }]));
    render(<OrderWorkbenchV2Page />);
    await screen.findByText('尚待出款的客戶');
    expect(clientMocks.loadSummaries).toHaveBeenCalledWith(expect.any(Function),
      { case_nos: ['CASE-DUE'], page_size: 1 }, expect.any(Object));
    fireEvent.change(screen.getByRole('textbox', { name: '搜尋案件編號或姓名' }),
      { target: { value: '尚待出款的客戶' } });
    expect(within(cardFor('CASE-DUE')).getByText('A003 王月嫂')).toBeVisible();
    expect(within(cardFor('CASE-DUE')).getByText(/2026-08-01.*2026-08-20/)).toBeVisible();
  });

  it('服務期間優先顯示實際日期，未開工明示約定，實際訖日未填不混入約定訖日', async () => {
    const cases = ['CASE-DATES-COMPLETE', 'CASE-DATES-PARTIAL', 'CASE-DATES-PLANNED'];
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage(cases.map((caseNo) =>
      timeline(caseNo, 'formal_service', 'in_progress'),
    ), { stageCounts: { formal_service: 3 } }));
    clientMocks.loadSummaries.mockResolvedValue(summaryPage(cases.map((caseNo, index) => ({
      ...orderSummary(caseNo, `客戶 ${index}`, '王月嫂', '2026-08-01', '2026-08-20'),
      actual_start_date: index < 2 ? '2026-08-03' : null,
      actual_end_date: index === 0 ? '2026-08-22' : null,
    }))));
    render(<OrderWorkbenchV2Page />);
    await screen.findByText('客戶 2');
    expect(screen.getByRole('columnheader', { name: '服務期間' })).toBeVisible();

    const complete = within(cardFor(cases[0])).getAllByRole('cell')[2];
    expect(complete.firstElementChild).toHaveTextContent('實際服務：2026-08-03 ~ 2026-08-22');
    expect(complete.querySelector('small')).toHaveTextContent('約定服務：2026-08-01 ~ 2026-08-20');
    const partial = within(cardFor(cases[1])).getAllByRole('cell')[2];
    expect(partial.firstElementChild).toHaveTextContent('實際服務：2026-08-03 起（訖日待填寫）');
    expect(partial.firstElementChild).not.toHaveTextContent('2026-08-20');
    const planned = within(cardFor(cases[2])).getAllByRole('cell')[2];
    expect(planned.firstElementChild).toHaveTextContent('約定服務：2026-08-01 ~ 2026-08-20');
    expect(planned).not.toHaveTextContent('實際服務：');
  });

  it('只查詢進行中案件，統計期間只查 Reporting、不改變待辦搜尋', async () => {
    clientMocks.getCoreStageTimelines.mockImplementation(async (params: OrderCoreStageProjectionQueryParams) => {
      return corePage([
        timeline('CASE-NORMAL', 'intake_validation', 'blocked', {
          blockers: [{ code: 'intake_blocked', message: '缺少必要資料' }],
          warnings: [{ code: 'intake_warning', message: '請確認聯絡資訊' }],
        }),
      ], {
        selectedStage: params.stage,
        stageCounts: { intake_validation: 1 },
        substatusCounts: { intake_blocked: 1 },
      });
    });

    render(<OrderWorkbenchV2Page />);
    await waitFor(() => expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledWith(
      expect.objectContaining({ workbench_scope: 'in_progress', stage: undefined }),
      expect.any(Object),
    ));

    const searchInput = screen.getByRole('textbox', { name: '搜尋案件編號或姓名' });
    const callsBeforeSearch = clientMocks.getCoreStageTimelines.mock.calls.length;
    fireEvent.change(searchInput, {
      target: { value: 'CASE-SEARCH' },
    });
    await waitFor(() => expect(screen.getByText('目前沒有符合條件的案件。')).toBeInTheDocument());
    expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(callsBeforeSearch);

    fireEvent.change(searchInput, { target: { value: '' } });
    await waitFor(() => expect(screen.getByText('CASE-NORMAL')).toBeInTheDocument());

    expect(screen.queryByRole('button', { name: '完成訂單' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '取消訂單' })).not.toBeInTheDocument();
    openStatistics();
    const statistics = screen.getByRole('region', { name: '案件受理統計' });
    expect(within(statistics).queryByText('UI 預覽・示意數據')).not.toBeInTheDocument();
    expect(statistics.querySelectorAll('dt')).toHaveLength(10);
    await waitFor(() => expect(statistics.querySelector('.workbench-statistics-total strong')!.textContent).toBe('12'));
    const initialTotal = statistics.querySelector('.workbench-statistics-total strong')!.textContent;
    fireEvent.change(within(statistics).getByLabelText('季度'), { target: { value: '2' } });
    expect(within(statistics).getByText('2026/04/01－2026/06/30')).toBeInTheDocument();
    await waitFor(() => expect(statistics.querySelector('.workbench-statistics-total strong')!.textContent).toBe('2'));
    expect(statistics.querySelector('.workbench-statistics-total strong')!.textContent).not.toBe(initialTotal);
    expect(statistics.querySelector('.workbench-statistics-annual strong')!.textContent).toBe('12');
    expect(within(statistics).getByLabelText('月份').querySelectorAll('option')).toHaveLength(4);
    fireEvent.change(within(statistics).getByLabelText('月份'), { target: { value: '5' } });
    expect(within(statistics).getByText('2026/05/01－2026/05/31')).toBeInTheDocument();
    fireEvent.change(within(statistics).getByLabelText('季度'), { target: { value: '4' } });
    expect(within(statistics).getByLabelText('月份')).toHaveValue('0');
    fireEvent.change(within(statistics).getByLabelText('年度'), { target: { value: '2025' } });
    expect(within(statistics).getByText('2025/10/01－2025/12/31')).toBeInTheDocument();
    await waitFor(() => expect(caseStatisticsQueryClient.query).toHaveBeenLastCalledWith(2025, 4, null, expect.any(Object)));
    expect(statistics.querySelectorAll('dt')).toHaveLength(10);
    expect(screen.getByText('CASE-NORMAL')).toBeInTheDocument();
    expect(screen.getByRole('region', { name: '13 個核心訂單階段' })).toBeInTheDocument();
    expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(callsBeforeSearch);
  });

  it('統計讀取失敗顯示缺值，可重試；看板重新整理會更新統計', async () => {
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([]));
    vi.mocked(caseStatisticsQueryClient.query).mockRejectedValueOnce(new Error('unavailable'));
    render(<OrderWorkbenchV2Page />);
    openStatistics();
    const retry = await screen.findByRole('button', { name: '統計讀取失敗・重試' });
    const statistics = screen.getByRole('region', { name: '案件受理統計' });
    expect(statistics.querySelector('.workbench-statistics-total strong')).toHaveTextContent('—');
    expect(statistics.querySelectorAll('dt')).toHaveLength(10);
    fireEvent.click(retry);
    await waitFor(() => expect(statistics.querySelector('.workbench-statistics-total strong')).toHaveTextContent('12'));
    const beforeRefresh = vi.mocked(caseStatisticsQueryClient.query).mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: '重新整理' }));
    await waitFor(() => expect(caseStatisticsQueryClient.query).toHaveBeenCalledTimes(beforeRefresh + 2));
  });

  it('快速切換統計月份時取消舊請求，晚到回應不覆蓋新數據', async () => {
    let resolveInitial!: (value: CaseStatisticsData) => void;
    vi.mocked(caseStatisticsQueryClient.query).mockReturnValueOnce(new Promise((resolve) => { resolveInitial = resolve; }));
    render(<WorkbenchCaseStatistics />);
    await waitFor(() => expect(caseStatisticsQueryClient.query).toHaveBeenCalledTimes(1));
    const signal = vi.mocked(caseStatisticsQueryClient.query).mock.calls[0][3]!.signal!;
    fireEvent.change(screen.getByLabelText('月份'), { target: { value: '5' } });
    const total = document.querySelector('.workbench-statistics-total strong')!;
    await waitFor(() => expect(total).toHaveTextContent('5'));
    expect(signal.aborted).toBe(true);
    resolveInitial(statisticsResult(2026, null, null));
    await waitFor(() => expect(total).toHaveTextContent('5'));
    expect(screen.getByText('2026/05/01－2026/05/31')).toBeInTheDocument();
  });

  it('案件受理依模板分組並使用 server 四欄指標；非市民保留六種狀態', async () => {
    const response = statisticsResult(2026, null, null);
    response.summary.order_established_count = 7;
    response.summary.negotiating_count = 2;
    response.summary.cancelled_count = 1;
    response.summary.review_rejected_count = 2;
    vi.mocked(caseStatisticsQueryClient.query).mockResolvedValue(response);
    const view = render(<WorkbenchCaseStatistics />);
    await waitFor(() => expect(document.querySelector('.application-statuses dd')).toHaveTextContent('7'));
    expect([...document.querySelectorAll('h3')].map((cell) => cell.textContent)).toEqual(['市民案件審核', '社福案件審核', '原住民案件審核', '申請案件狀況']);
    expect([...document.querySelectorAll('.application-statuses dt')].map((cell) => cell.textContent)).toEqual(['訂單成立', '洽談中', '取消', '審核不符合']);
    expect([...document.querySelectorAll('.application-statuses dd')].map((cell) => cell.textContent)).toEqual(['7', '2', '1', '2']);
    view.unmount();
    vi.mocked(caseStatisticsQueryClient.query).mockResolvedValue({ ...response, case_category: 'non_citizen' });
    render(<WorkbenchCaseStatistics caseCategory="non_citizen" />);
    await waitFor(() => expect(document.querySelector('.statuses dd')).toHaveTextContent('12'));
    expect([...document.querySelectorAll('.statuses dt')].map((cell) => cell.textContent)).toEqual(['待補件', '洽談中', '訂單成立', '服務中', '訂單取消']);
    expect(document.querySelector('.qualifications')).toBeNull();
  });

  it('未分類的不符合案件與週報同樣顯示未知，不將缺值顯示成零', async () => {
    const response = statisticsResult(2026, null, null);
    vi.mocked(caseStatisticsQueryClient.query).mockResolvedValue({ ...response, summary: {
      ...response.summary, general_eligible_count: 11, general_ineligible_count: null,
      subsidized_ineligible_count: null, indigenous_ineligible_count: null, unclassified_qualification_count: 1,
    } });
    render(<WorkbenchCaseStatistics />);
    await screen.findByText('部分資料待確認');
    const cells = document.querySelectorAll('.workbench-statistics-grid.qualifications dd');
    expect(cells[1]).toHaveTextContent('—');
    expect(cells[3]).toHaveTextContent('—');
    expect(document.querySelector('.workbench-statistics-total strong')).toHaveTextContent('12');
  });

  it('快速切換篩選時忽略已失效 request 的晚到 response', async () => {
    let resolveInitial!: (value: ReturnType<typeof corePage>) => void;
    const initialRequest = new Promise<ReturnType<typeof corePage>>((resolve) => {
      resolveInitial = resolve;
  });
    clientMocks.getCoreStageTimelines
      .mockReturnValueOnce(initialRequest)
      .mockResolvedValueOnce(corePage([
        timeline('CASE-FRESH', 'formal_service', 'in_progress'),
      ], {
        selectedStage: 'formal_service',
        stageCounts: { formal_service: 1 },
        substatusCounts: { service_in_progress: 1 },
      }));

    render(<OrderWorkbenchV2Page />);
    await waitFor(() => expect(clientMocks.getCoreStageTimelines).toHaveBeenCalledTimes(1));
    const pendingStage = screen.getByRole('button', { name: /10 服務中/ });
    expect(pendingStage).toHaveTextContent('—');
    fireEvent.click(pendingStage);

    await waitFor(() => expect(screen.getByText('CASE-FRESH')).toBeInTheDocument());
    resolveInitial(corePage([
      timeline('CASE-STALE', 'intake_validation', 'not_started'),
    ], {
      selectedStage: 'intake_validation',
      stageCounts: { intake_validation: 1 },
      substatusCounts: { intake_pending: 1 },
    }));

    await Promise.resolve();
    await Promise.resolve();
    expect(screen.queryByText('CASE-STALE')).not.toBeInTheDocument();
    expect(screen.getByText('CASE-FRESH')).toBeInTheDocument();
  });

  it('月嫂結算中帶有待補助款核銷提醒時，顯示非阻塞提醒文案且不標示為阻塞', async () => {
    const subsidyTimeline = timeline('115000038', 'staff_payout', 'in_progress', {
      lifecycle: '訂單完成',
      warnings: [{ code: 'staff_payout_subsidy_pending', message: '待補助款核銷（預計 2027-01-15）' }],
    });
    clientMocks.getCoreStageTimelines.mockResolvedValue(corePage([subsidyTimeline], {
      stageCounts: { staff_payout: 1 },
    }));
    clientMocks.loadSummaries.mockResolvedValue(summaryPage([
      { ...orderSummary('115000038', '陳小姐', '王月嫂', '2026-11-01', '2026-11-30'), order_status: '訂單完成' },
    ]));

    render(<OrderWorkbenchV2Page />);

    const row = await waitFor(() => cardFor('115000038'));
    expect(row).toHaveTextContent('提醒 · 月嫂端結算');
    expect(row).toHaveTextContent('待補助款核銷（預計 2027-01-15）');
    expect(row.querySelector('.order-v2-notice.warning')).not.toBeNull();
    expect(row.querySelector('.order-v2-notice.blocked')).toBeNull();
  });

  it('正式API 無法使用時顯示明確錯誤，且不使用舊 projection fallback', async () => {
    clientMocks.getCoreStageTimelines.mockRejectedValue(
      new Error('503 core-stage source unavailable'),
    );

    render(<OrderWorkbenchV2Page />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('暫時無法讀取案件清單。請按「重試」。');
    expect(alert).not.toHaveTextContent('503 core-stage source unavailable');
    expect(within(alert).getByRole('button', { name: '重試' })).toBeVisible();
    expect(screen.queryByRole('article')).not.toBeInTheDocument();
  });
});
