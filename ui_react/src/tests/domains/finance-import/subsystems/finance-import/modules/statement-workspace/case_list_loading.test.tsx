import { useEffect, useState } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FinanceCaseList } from '../../../../../../../components/FinanceCaseList';
import { financeAccountingClient, type CaseAccounting } from '../../../../../../../api/finance_import/finance_accounting_client';
import { paymentOverdueReminderClient } from '../../../../../../../api/line_order_groups/payment_overdue_reminder_client';
import { ordersQueryClient } from '../../../../../../../api/orders/order_query_client';
import { orderCoreStageProjectionClient } from '../../../../../../../api/orders/order_core_stage_projection_client';
import {
  CORE_STAGE_CODES,
  SUBSTATUS_BY_STAGE_STATUS,
  OrderCoreStageTimelinePageSchema,
  type OrderCoreStageTimelinePage,
} from '../../../../../../../api/orders/order_core_stage_projection_schemas';
import { notifyCaseAccountingChanged, subscribeCaseAccountingChanges } from '../../../../../../../api/shared/case_accounting_changes';

vi.mock('../../../../../../../api/orders/order_query_client', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../../../../api/orders/order_query_client')>(),
  ordersQueryClient: { getOrderSummaries: vi.fn() },
}));
vi.mock('../../../../../../../api/orders/order_core_stage_projection_client', () => ({
  orderCoreStageProjectionClient: { getCoreStageTimelines: vi.fn() },
}));
vi.mock('../../../../../../../api/finance_import/finance_accounting_client', () => ({
  financeAccountingClient: { query: vi.fn() },
}));
vi.mock('../../../../../../../api/line_order_groups/payment_overdue_reminder_client', () => ({
  paymentOverdueReminderClient: { case: vi.fn() },
}));

type SummaryPage = Awaited<ReturnType<typeof ordersQueryClient.getOrderSummaries>>;
type Version = 'v' | 'old' | 'new';
type Source = 'summary' | 'stages';
const cases = Array.from({ length: 201 }, (_, index) => `CASE-${String(index + 1).padStart(3, '0')}`);
const lastCase = 'CASE-201';
const firstCase = 'CASE-001';

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

function summaryPage(items: string[], version: Version, next_cursor: string | null = null): SummaryPage {
  return {
    items: items.map(case_no => ({
      case_no, client_name: version === 'new' ? '合成新版客戶' : '合成舊版客戶', order_status: '訂單成立',
      staff_name: null, identity_status: null, start_date: null, end_date: null,
      actual_start_date: null, actual_end_date: null, service_days: null, total_employer_self_pay_payable: null,
    })),
    next_cursor, etag: 'a'.repeat(64),
  };
}

function stagePage(items: string[], version: Version, next_cursor: string | null = null): OrderCoreStageTimelinePage {
  const newCount = version === 'new' ? 201 : 200;
  return OrderCoreStageTimelinePageSchema.parse({
    items: items.map(case_no => {
      const current = case_no === lastCase && version !== 'new' ? 7 : 8;
      return {
        case_no, base_revision: version === 'new' ? 1 : 0, lifecycle_status: '訂單成立', branch_type: 'normal',
        current_core_stage_code: current === 7 ? 'external_signing_completion' : 'deposit_settlement',
        current_core_stage_ordinal: current, historical_current_owner_stage_code: null, historical_current_owner_stage_ordinal: null,
        source_projection_digest: 'b'.repeat(64),
        core_stages: CORE_STAGE_CODES.map((code, index) => {
          const status = index + 1 < current ? 'completed' : index + 1 === current ? 'in_progress' : 'not_started';
          return {
            ordinal: index + 1, code, label: code, owner: 'Synthetic owner', status,
            substatus_code: SUBSTATUS_BY_STAGE_STATUS[code][status],
            source: { owner: 'Synthetic owner', identity: case_no, version: version === 'new' ? 1 : 0 },
            occurred_at: null, blockers: [], warnings: [], available_read_actions: [], availability_reason: null,
          };
        }),
      };
    }),
    stage_counts: Object.fromEntries(CORE_STAGE_CODES.map(code => [code, code === 'deposit_settlement' ? newCount : code === 'external_signing_completion' ? 201 - newCount : 0])),
    substatus_counts: {}, historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 },
    next_cursor, etag: 'b'.repeat(64),
  });
}

function accounting(case_no: string): CaseAccounting {
  return {
    case_no, client_name: '合成客戶', receivable_ntd: 6000, received_ntd: 0, payable_ntd: null, paid_ntd: null,
    staff_receivable_ntd: 12000, pending_warning_count: 0, client_items: [], staff_items: [], transactions: [], warnings: [],
    ongoing_completed: false,
    collection_progress: { stage: 'deposit', sources_complete: true, expected_ntd: 6000, received_ntd: 0, remaining_ntd: 6000, due_date: '2099-11-05' },
  };
}

function NotifiedList() {
  const [revision, setRevision] = useState(0);
  useEffect(() => subscribeCaseAccountingChanges(() => setRevision(value => value + 1)), []);
  return <FinanceCaseList onCase={() => {}} revision={revision} />;
}

function pagedQueries() {
  let version: Version = 'v';
  const reads: { version: Version; source: Source; cursor: string | undefined }[] = [];
  vi.mocked(ordersQueryClient.getOrderSummaries).mockImplementation(async params => {
    reads.push({ version, source: 'summary', cursor: params?.after_case_no });
    const start = params?.after_case_no ? cases.indexOf(params.after_case_no) + 1 : 0;
    const items = cases.slice(start, start + 100);
    return summaryPage(items, version, start + 100 < cases.length ? items.at(-1) ?? null : null);
  });
  vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).mockImplementation(async params => {
    reads.push({ version, source: 'stages', cursor: params?.after_case_no });
    const start = params?.after_case_no ? cases.indexOf(params.after_case_no) + 1 : 0;
    const items = cases.slice(start, start + 200);
    return stagePage(items, version, start + 200 < cases.length ? items.at(-1) ?? null : null);
  });
  return { reads, update(next: Version) { version = next; } };
}

function expectCompleteNewView() {
  expect(screen.getByText(/搜尋範圍共 201 案/)).toBeInTheDocument();
  for (const caseNo of [firstCase, lastCase]) {
    const row = screen.getByRole('row', { name: new RegExp(caseNo) });
    expect(row).toHaveTextContent('合成新版客戶');
    expect(row).toHaveTextContent('12,000');
    expect(row).toHaveTextContent('待收訂金');
  }
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal('BroadcastChannel', undefined);
  vi.mocked(financeAccountingClient.query).mockImplementation(async caseNo => accounting(caseNo));
  vi.mocked(paymentOverdueReminderClient.case).mockResolvedValue([]);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('案件列表初載及完整刷新', () => {
  it('A1-first-readable exposes settled accounting before the other cases finish without claiming completeness', async () => {
    const initialCases = cases.slice(0, 5);
    const held = initialCases.slice(1).map(caseNo => ({ caseNo, result: deferred<CaseAccounting>() }));
    const onCase = vi.fn();
    vi.mocked(ordersQueryClient.getOrderSummaries).mockResolvedValue(summaryPage(initialCases, 'v'));
    vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).mockResolvedValue(stagePage(initialCases, 'v'));
    vi.mocked(financeAccountingClient.query).mockImplementation(caseNo => held.find(item => item.caseNo === caseNo)?.result.promise ?? Promise.resolve(accounting(caseNo)));
    render(<FinanceCaseList onCase={onCase} />);
    expect(screen.getByPlaceholderText('案件編號、客戶或月嫂')).toBeInTheDocument();
    const open = await screen.findByRole('button', { name: firstCase });
    expect(screen.getByRole('row', { name: new RegExp(firstCase) })).toHaveTextContent('12,000');
    expect(screen.getByText(/結果尚未齊全，已讀取 1 案/)).toBeInTheDocument();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
    fireEvent.click(open);
    expect(onCase).toHaveBeenCalledWith(firstCase);
    await act(async () => { held.forEach(item => item.result.resolve(accounting(item.caseNo))); });
    await screen.findByText(/搜尋範圍共 5 案/);
    expect(screen.getByRole('button', { name: initialCases[4] })).toBeInTheDocument();
  });

  it.each<Source>(['summary', 'stages'])('A6b keeps the old full view until both sources and accounting finish, last source %s', async source => {
    const queries = pagedQueries();
    const summary = vi.mocked(ordersQueryClient.getOrderSummaries).getMockImplementation();
    const stages = vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).getMockImplementation();
    if (!summary || !stages) throw new Error('Missing query fixture');
    const lastSummary = deferred<SummaryPage>();
    const lastStages = deferred<OrderCoreStageTimelinePage>();
    const lastAccounting = deferred<CaseAccounting>();
    let refreshing = false;
    let blocked = false;
    vi.mocked(ordersQueryClient.getOrderSummaries).mockImplementation((params, options) => {
      if (refreshing && source === 'summary' && params?.after_case_no === cases[199]) {
        blocked = true;
        return lastSummary.promise;
      }
      return summary(params, options);
    });
    vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).mockImplementation((params, options) => {
      if (refreshing && source === 'stages' && params?.after_case_no === cases[199]) {
        blocked = true;
        return lastStages.promise;
      }
      return stages(params, options);
    });
    render(<NotifiedList />);
    await screen.findByText(/搜尋範圍共 200 案/);
    refreshing = true;
    queries.update('new');
    vi.mocked(financeAccountingClient.query).mockImplementation(caseNo => caseNo === lastCase ? lastAccounting.promise : Promise.resolve(accounting(caseNo)));
    act(() => notifyCaseAccountingChanged(lastCase));
    const other: Source = source === 'summary' ? 'stages' : 'summary';
    await waitFor(() => {
      expect(blocked).toBe(true);
      expect(queries.reads.filter(read => read.version === 'new' && read.source === other).map(read => read.cursor)).toEqual(other === 'summary' ? [undefined, cases[99], cases[199]] : [undefined, cases[199]]);
    });
    expect(screen.getByRole('row', { name: new RegExp(firstCase) })).toHaveTextContent('合成舊版客戶');
    expect(screen.getByText(/上次完整結果符合篩選共 200 案/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: lastCase })).not.toBeInTheDocument();
    await act(async () => {
      lastSummary.resolve(summaryPage([lastCase], 'new'));
      lastStages.resolve(stagePage([lastCase], 'new'));
    });
    await waitFor(() => expect(financeAccountingClient.query).toHaveBeenCalledWith(lastCase, expect.anything()));
    expect(screen.getByRole('row', { name: new RegExp(firstCase) })).toHaveTextContent('合成舊版客戶');
    await act(async () => lastAccounting.resolve(accounting(lastCase)));
    await screen.findByText(/搜尋範圍共 201 案/);
    expectCompleteNewView();
    expect(queries.reads.filter(read => read.version === 'new' && read.source === other).map(read => read.cursor)).toEqual(other === 'summary' ? [undefined, cases[99], cases[199]] : [undefined, cases[199]]);
  });

  it('A8b keeps visible new facts after two committed notifications overlap and cancelled old accounting still arrives', async () => {
    const queries = pagedQueries();
    render(<NotifiedList />);
    await screen.findByText(/搜尋範圍共 200 案/);
    const search = screen.getByPlaceholderText('案件編號、客戶或月嫂');
    const stageFilter = screen.getByLabelText('目前階段');
    const timingFilter = screen.getByLabelText('時效篩選');
    fireEvent.change(stageFilter, { target: { value: 'deposit' } });
    fireEvent.change(timingFilter, { target: { value: 'future' } });
    const late = deferred<CaseAccounting>();
    const oldCalls: { caseNo: string; signal: AbortSignal | undefined }[] = [];
    const oldResponses: Promise<CaseAccounting>[] = [];
    let delivered = 0;
    vi.mocked(financeAccountingClient.query).mockImplementation((caseNo, signal) => {
      oldCalls.push({ caseNo, signal });
      const result = late.promise.then(() => { delivered += 1; return accounting(caseNo); });
      oldResponses.push(result);
      return result;
    });
    queries.update('old');
    act(() => notifyCaseAccountingChanged(firstCase));
    await waitFor(() => expect(oldCalls).toHaveLength(4));
    expect(oldCalls.every(call => call.signal?.aborted === false)).toBe(true);
    expect(queries.reads.filter(read => read.version === 'old' && read.source === 'summary').map(read => read.cursor)).toEqual([undefined, cases[99], cases[199]]);
    expect(queries.reads.filter(read => read.version === 'old' && read.source === 'stages').map(read => read.cursor)).toEqual([undefined, cases[199]]);
    expect(delivered).toBe(0);
    queries.update('new');
    vi.mocked(financeAccountingClient.query).mockImplementation(async caseNo => accounting(caseNo));
    act(() => notifyCaseAccountingChanged(lastCase));
    await screen.findByText(/搜尋範圍共 201 案/);
    expectCompleteNewView();
    expect(oldCalls.every(call => call.signal?.aborted === true)).toBe(true);
    await act(async () => {
      late.resolve(accounting(firstCase));
      await Promise.all(oldResponses);
    });
    expect(delivered).toBe(4);
    expectCompleteNewView();
    expect(search).toHaveValue('');
    expect(stageFilter).toHaveValue('deposit');
    expect(timingFilter).toHaveValue('future');
    expect(queries.reads.filter(read => read.version === 'new' && read.source === 'summary').map(read => read.cursor)).toEqual([undefined, cases[99], cases[199]]);
    expect(queries.reads.filter(read => read.version === 'new' && read.source === 'stages').map(read => read.cursor)).toEqual([undefined, cases[199]]);
  });

  it.each([
    'summary-page-2', 'summary-page-3', 'stage-page-2',
    'stage-counts', 'substatus-counts', 'historical-counts',
    'stage-duplicate', 'stage-descending', 'stage-empty-continuation', 'stage-wrong-cursor',
    'summary-repeated-cursor', 'summary-wrong-cursor',
  ])('A6c-A6d preserves a readable complete old view after %s, then replaces only on successful retry', async fault => {
    const queries = pagedQueries();
    const summary = vi.mocked(ordersQueryClient.getOrderSummaries).getMockImplementation();
    const stages = vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).getMockImplementation();
    if (!summary || !stages) throw new Error('Missing query fixture');
    render(<NotifiedList />);
    await screen.findByText(/搜尋範圍共 200 案/);
    queries.update('new');
    vi.mocked(ordersQueryClient.getOrderSummaries).mockImplementation(async (params, options) => {
      if (fault === 'summary-page-2' && params?.after_case_no === cases[99]) throw new Error('Synthetic page failure');
      if (fault === 'summary-page-3' && params?.after_case_no === cases[199]) throw new Error('Synthetic page failure');
      const page = await summary(params, options);
      if (params?.after_case_no === cases[99] && fault === 'summary-repeated-cursor') return { ...page, next_cursor: cases[99] };
      if (params?.after_case_no === cases[99] && fault === 'summary-wrong-cursor') return { ...page, next_cursor: cases[198] };
      return page;
    });
    vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).mockImplementation(async (params, options) => {
      if (fault === 'stage-page-2' && params?.after_case_no) throw new Error('Synthetic page failure');
      const page = await stages(params, options);
      if (!params?.after_case_no) return page;
      if (fault === 'stage-counts') return { ...page, stage_counts: { ...page.stage_counts, deposit_settlement: 200 } };
      if (fault === 'substatus-counts') return { ...page, substatus_counts: { deposit_pending: 1, deposit_in_progress: 0, deposit_blocked: 0, deposit_settled: 0, deposit_unpaid_override: 0, deposit_unavailable: 0 } };
      if (fault === 'historical-counts') return { ...page, historical_lifecycle_counts: { ...page.historical_lifecycle_counts, unserved: 1 } };
      if (fault === 'stage-duplicate') return stagePage([firstCase], 'new');
      if (fault === 'stage-descending') return stagePage([lastCase, 'CASE-200'], 'new');
      if (fault === 'stage-empty-continuation') return { ...page, items: [], next_cursor: lastCase };
      if (fault === 'stage-wrong-cursor') return { ...page, next_cursor: 'CASE-202' };
      return page;
    });
    act(() => notifyCaseAccountingChanged(lastCase));
    expect(await screen.findByRole('alert')).toHaveTextContent('資料尚未更新');
    expect(screen.getByText(/上次完整結果符合篩選共 200 案/)).toBeInTheDocument();
    expect(screen.getAllByRole('row')).toHaveLength(201);
    for (const row of screen.getAllByRole('row').slice(1)) expect(row).toHaveTextContent('合成舊版客戶');
    expect(screen.queryByRole('button', { name: lastCase })).not.toBeInTheDocument();
    expect(screen.queryByText(/搜尋範圍共 201 案/)).not.toBeInTheDocument();
    vi.mocked(ordersQueryClient.getOrderSummaries).mockImplementation(summary);
    vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).mockImplementation(stages);
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await screen.findByText(/搜尋範圍共 201 案/);
    expectCompleteNewView();
  });

  it('A6c-initial distinguishes a failed first load from an empty successful result', async () => {
    vi.mocked(ordersQueryClient.getOrderSummaries).mockRejectedValue(new Error('Synthetic unavailable'));
    vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).mockResolvedValue(stagePage([], 'v'));
    render(<FinanceCaseList onCase={() => {}} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('查詢案件');
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
  });

  it('A9 retains owner amounts when only notices fail', async () => {
    vi.mocked(ordersQueryClient.getOrderSummaries).mockResolvedValue(summaryPage([firstCase], 'v'));
    vi.mocked(orderCoreStageProjectionClient.getCoreStageTimelines).mockResolvedValue(stagePage([firstCase], 'v'));
    vi.mocked(paymentOverdueReminderClient.case).mockRejectedValue(new Error('Synthetic notice unavailable'));
    render(<FinanceCaseList onCase={() => {}} />);
    const row = await screen.findByRole('row', { name: new RegExp(firstCase) });
    expect(row).toHaveTextContent('12,000');
    expect(row).toHaveTextContent('通知紀錄待確認');
    expect(within(row).queryByText('尚無成功通知紀錄')).not.toBeInTheDocument();
  });
});
