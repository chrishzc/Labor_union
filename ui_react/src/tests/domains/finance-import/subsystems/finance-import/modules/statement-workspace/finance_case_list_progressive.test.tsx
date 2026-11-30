import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FinanceCaseList } from '../../../../../../../components/FinanceCaseList';
import * as orderLoader from '../../../../../../../api/orders/order_query_client';
import * as timelineLoader from '../../../../../../../api/orders/load_all_core_stage_timelines';
import type { OrderSummaryItem } from '../../../../../../../api/orders/order_query_schemas';
import { CORE_STAGE_CODES, SUBSTATUS_BY_STAGE_STATUS, OrderCoreStageTimelinePageSchema, type OrderCoreStageTimeline } from '../../../../../../../api/orders/order_core_stage_projection_schemas';
import { financeAccountingClient, type CaseAccounting } from '../../../../../../../api/finance_import/finance_accounting_client';
import { paymentOverdueReminderClient, type CasePaymentReminder, type CasePaymentReminderBatchResult } from '../../../../../../../api/line_order_groups/payment_overdue_reminder_client';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';

function deferred<T>() {
  let resolve: (value: T | PromiseLike<T>) => void = () => { throw new Error('Deferred not initialized'); };
  let reject: (reason?: unknown) => void = () => { throw new Error('Deferred not initialized'); };
  const promise = new Promise<T>((accept, fail) => { resolve = accept; reject = fail; });
  return { promise, resolve, reject };
}
type PendingCase = {
  accounting: ReturnType<typeof deferred<CaseAccounting>>;
};
const cases = ['SYN-P-001', 'SYN-P-002', 'SYN-P-003', 'SYN-P-004'];
const digest = 'b'.repeat(64);
let pending: Map<string, PendingCase>;
let noticeResults: Map<string, CasePaymentReminderBatchResult>;
const sentNotice: CasePaymentReminder = {
  case_no: 'SYN-P-001', payment_stage: 'deposit', payment: null, recipient_label: '合成收件者', can_send: false,
  unavailable_reason: null, message: null, history: [], last_sent_at: '2026-01-01T00:00:00Z',
};

function order(case_no: string): OrderSummaryItem {
  return { case_no, client_name: `合成客戶 ${case_no}`, order_status: '訂單成立', staff_name: '合成人員', identity_status: null, start_date: null, end_date: null, actual_start_date: null, actual_end_date: null, service_days: null, total_employer_self_pay_payable: null };
}
function timeline(case_no: string): OrderCoreStageTimeline {
  return {
    case_no, base_revision: 1, lifecycle_status: '訂單成立', branch_type: 'normal', current_core_stage_code: 'deposit_settlement', current_core_stage_ordinal: 8,
    historical_current_owner_stage_code: null, historical_current_owner_stage_ordinal: null, source_projection_digest: digest,
    core_stages: CORE_STAGE_CODES.map((code, index) => {
      const status = index < 7 ? 'completed' : index === 7 ? 'in_progress' : 'not_started';
      const substatus_code = SUBSTATUS_BY_STAGE_STATUS[code][status];
      if (!substatus_code) throw new Error(`Missing synthetic stage ${code}`);
      return { ordinal: index + 1, code, label: code, owner: 'Synthetic owner', status, substatus_code, source: { owner: 'Synthetic owner', identity: case_no, version: 1 }, occurred_at: null, blockers: [], warnings: [], available_read_actions: [], availability_reason: null };
    }),
  };
}
function accounting(case_no: string, amount = 11000, completed = false, sourcesComplete = true): CaseAccounting {
  return { case_no, client_name: `合成客戶 ${case_no}`, receivable_ntd: 5000, received_ntd: 1000, payable_ntd: 9000, paid_ntd: 0, staff_receivable_ntd: 9000, case_total_ntd: amount,
    pending_warning_count: 0, warnings: [], transactions: [], client_items: [], staff_items: [], ongoing_completed: completed,
    collection_progress: { stage: 'deposit', sources_complete: sourcesComplete, expected_ntd: 5000, received_ntd: 1000, remaining_ntd: 4000, due_date: '2099-12-31' } };
}
function generation(ids = cases): void {
  pending = new Map(ids.map(id => [id, { accounting: deferred<CaseAccounting>() }]));
  vi.mocked(orderLoader.loadAllOrderSummaries).mockResolvedValue({ items: ids.map(order), next_cursor: null, etag: digest });
  vi.mocked(timelineLoader.loadAllCoreStageTimelines).mockResolvedValue(OrderCoreStageTimelinePageSchema.parse({
    items: ids.map(timeline), stage_counts: Object.fromEntries(CORE_STAGE_CODES.map(code => [code, 0])), substatus_counts: {},
    historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 }, next_cursor: null, etag: digest,
  }));
}
function pendingCase(id: string): PendingCase {
  const value = pending.get(id);
  if (!value) throw new Error(`Missing synthetic case ${id}`);
  return value;
}
async function finish(id: string, amount = 11000, completed = false, sourcesComplete = true): Promise<void> {
  const value = pendingCase(id);
  await act(async () => { value.accounting.resolve(accounting(id, amount, completed, sourcesComplete)); });
}
function rowIds(): string[] {
  return screen.queryAllByRole('button', { name: /^SYN-P-/ }).map(button => button.textContent ?? '');
}
function expectAmount(id: string, amount: string): void {
  const row = screen.getByRole('button', { name: id }).closest('tr');
  if (!row) throw new Error(`Missing visible case ${id}`);
  expect(within(row).getByText(amount)).toBeVisible();
}
const staleText = '更新中，顯示上次資料';
function expectStale(id: string, stale: boolean): void {
  const row = screen.getByRole('button', { name: id }).closest('tr');
  if (!row) throw new Error(`Missing visible case ${id}`);
  if (!stale) {
    expect(within(row).queryByText(staleText)).not.toBeInTheDocument();
    expect(row).not.toHaveAccessibleDescription(staleText);
    return;
  }
  const staleMark = within(row).queryByText(staleText);
  if (!staleMark) throw new Error('STALE_ROW_MARK_MISSING');
  expect(staleMark).toBeVisible();
  expect(row).toHaveAccessibleDescription(staleText);
  const descriptionIds = row.getAttribute('aria-describedby')?.split(/\s+/) ?? [];
  expect(descriptionIds.some(id => document.getElementById(id)?.textContent === staleText)).toBe(true);
}
function expectIncomplete(): void {
  expect(screen.getByRole('button', { name: '查詢案件' })).toBeDisabled();
  expect(screen.getByText('—')).toBeVisible();
  expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
  expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
}
async function loaded(): Promise<void> {
  await waitFor(() => expect(screen.getByRole('button', { name: '查詢案件' })).toBeEnabled());
}
async function started(id = 'SYN-P-004'): Promise<void> {
  await waitFor(() => expect(financeAccountingClient.query).toHaveBeenCalledWith(id, expect.any(AbortSignal)));
}

beforeEach(() => {
  vi.spyOn(orderLoader, 'loadAllOrderSummaries');
  vi.spyOn(timelineLoader, 'loadAllCoreStageTimelines');
  vi.spyOn(financeAccountingClient, 'query').mockImplementation(caseNo => pendingCase(caseNo).accounting.promise);
  noticeResults = new Map();
  vi.spyOn(paymentOverdueReminderClient, 'cases').mockImplementation(async caseNos => caseNos.map(case_no =>
    noticeResults.get(case_no) ?? { status: 'success', case_no, notices: [] }));
  generation();
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('Finance case list cursor pages over complete owner results', () => {
  it('shows the canonical case total, exact large amounts and true zero while missing or failed reads stay unknown', async () => {
    const ids = ['SYN-P-001', 'SYN-P-002', 'SYN-P-003', 'SYN-P-004', 'SYN-P-005', 'SYN-P-006', 'SYN-P-007'];
    generation(ids);
    vi.mocked(orderLoader.loadAllOrderSummaries).mockResolvedValue({
      items: ids.map(id => id === ids[6] ? { ...order(id), order_status: '成立後未服務' } : order(id)),
      next_cursor: null, etag: digest,
    });
    const totals = new Map<string, CaseAccounting['case_total_ntd']>([
      [ids[0], 12000], [ids[1], 0], [ids[2], 9007199254740993n], [ids[3], null], [ids[4], undefined],
    ]);
    vi.mocked(financeAccountingClient.query).mockImplementation(async (id): Promise<CaseAccounting> => {
      if (id === ids[5]) throw new Error('Synthetic accounting source failed');
      if (id === ids[6]) return { ...accounting(id), case_total_ntd: 12000, staff_items: [{
        identity: 'unserved-staff', direction: 'payable', label: '薪資', party: '合成人員',
        expected_ntd: 321, actual_ntd: 0, has_payment: false, version: '1', due_date: null,
      }] };
      return { ...accounting(id), case_total_ntd: totals.get(id) };
    });
    render(<FinanceCaseList onCase={vi.fn()} />);
    await loaded();
    const amounts = ids.map(id => within(screen.getByRole('row', { name: new RegExp(id) })).getAllByRole('cell')[3]);
    expect(amounts.map(cell => cell.textContent)).toEqual([
      'NT$ 12,000', 'NT$ 0', 'NT$ 9,007,199,254,740,993', '待確認', '待確認', '待確認', 'NT$ 321',
    ]);
    expect(screen.getByRole('row', { name: /SYN-P-006/ })).toHaveTextContent('帳務來源待確認');
    expect(screen.getByText(/1 案期別待確認/)).toBeVisible();
  });

  it('keeps a failed accounting stage unresolved through filtering, retries to the real match and distinguishes true zero', async () => {
    generation(['SYN-P-001', 'SYN-P-002']);
    let firstCaseUnavailable = true;
    vi.mocked(financeAccountingClient.query).mockImplementation(async (id): Promise<CaseAccounting> => {
      if (id === 'SYN-P-001' && firstCaseUnavailable) throw new Error('Synthetic accounting source failed');
      const result = accounting(id);
      return id === 'SYN-P-001' ? { ...result, collection_progress: {
        stage: 'first', sources_complete: true, expected_ntd: 5000, received_ntd: 1000, remaining_ntd: 4000, due_date: '2099-12-31',
      } } : result;
    });
    render(<FinanceCaseList onCase={vi.fn()} />);
    await loaded();
    expect(screen.getByRole('row', { name: /SYN-P-002/ })).toHaveTextContent('NT$ 11,000');
    expect(screen.getByText(/1 案期別待確認/)).toBeVisible();
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'first' } });
    expect(rowIds()).toEqual([]);
    expect(screen.getByText(/1 案期別待確認/)).toBeVisible();
    expect(screen.getByText('—')).toBeVisible();
    expect(screen.queryByText(/搜尋範圍共 0 案/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
    firstCaseUnavailable = false;
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await loaded();
    expect(rowIds()).toEqual(['SYN-P-001']);
    expect(screen.getByText(/搜尋範圍共 1 案/)).toBeVisible();
    expect(screen.queryByText(/案期別待確認/)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'second' } });
    expect(rowIds()).toEqual([]);
    expect(screen.getByText(/搜尋範圍共 0 案/)).toBeVisible();
    expect(screen.getByText('目前沒有符合條件的進行中案件。')).toBeVisible();
  });

  it('keeps duplicate display keys distinct across consecutive pages and filters the last case before paging', async () => {
    const ids = Array.from({ length: 41 }, (_, index) => `SYN-P-${String(index + 1).padStart(3, '0')}`);
    generation([...ids].reverse());
    vi.mocked(orderLoader.loadAllOrderSummaries).mockResolvedValue({
      items: [...ids].reverse().map(id => ({ ...order(id), client_name: '同名客戶', staff_name: '同名月嫂', actual_start_date: '2026-01-01' })),
      next_cursor: null, etag: digest,
    });
    vi.mocked(financeAccountingClient.query).mockImplementation(async (id): Promise<CaseAccounting> => {
      const result = accounting(id);
      return id === ids[40] ? { ...result, collection_progress: {
        stage: 'scheme', sources_complete: true, expected_ntd: null, received_ntd: null, remaining_ntd: null, due_date: null,
      } } : result;
    });
    const onCase = vi.fn();
    render(<FinanceCaseList onCase={onCase} />);
    await loaded();
    expect(rowIds()).toEqual(ids.slice(0, 20));
    expect(screen.getByText(/搜尋範圍共 41 案/)).toBeVisible();
    expect(screen.getByRole('button', { name: '上一頁' })).toBeDisabled();
    const visited = [...rowIds()];
    fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
    expect(rowIds()).toEqual(ids.slice(20, 40));
    visited.push(...rowIds());
    fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
    expect(rowIds()).toEqual(ids.slice(40));
    visited.push(...rowIds());
    expect(visited).toEqual(ids);
    expect(new Set(visited).size).toBe(41);
    expect(screen.getByRole('button', { name: '下一頁' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: ids[40] }));
    expect(onCase).toHaveBeenCalledWith(ids[40]);
    expect(rowIds()).toEqual(ids.slice(40));
    fireEvent.click(screen.getByRole('button', { name: '上一頁' }));
    expect(rowIds()).toEqual(ids.slice(20, 40));
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'scheme' } });
    expect(rowIds()).toEqual(ids.slice(40));
    expect(screen.getByText(/搜尋範圍共 1 案/)).toBeVisible();
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'second' } });
    expect(rowIds()).toEqual([]);
    expect(screen.getByText('目前沒有符合條件的進行中案件。')).toBeVisible();
    expect(financeAccountingClient.query).toHaveBeenCalledTimes(41);
  });

  it('retains the filtered final-page cursor when its accounting refresh fails and restores that page on retry', async () => {
    const ids = Array.from({ length: 21 }, (_, index) => `SYN-P-${String(index + 1).padStart(3, '0')}`);
    generation(ids);
    let lastCaseUnavailable = false;
    vi.mocked(financeAccountingClient.query).mockImplementation(async (id): Promise<CaseAccounting> => {
      if (id === ids[20] && lastCaseUnavailable) throw new Error('Synthetic accounting source failed');
      return accounting(id);
    });
    const view = render(<FinanceCaseList onCase={vi.fn()} />);
    await loaded();
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'deposit' } });
    fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
    expect(rowIds()).toEqual(ids.slice(20));

    lastCaseUnavailable = true;
    view.rerender(<FinanceCaseList onCase={vi.fn()} revision={1} />);
    await loaded();
    expect(rowIds()).toEqual([]);
    expect(screen.getByText(/1 案期別待確認/)).toBeVisible();
    expect(screen.getByText('—')).toBeVisible();
    expect(screen.getByRole('button', { name: '上一頁' })).toBeEnabled();
    expect(screen.queryByText(/搜尋範圍共/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();

    lastCaseUnavailable = false;
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await loaded();
    expect(rowIds()).toEqual(ids.slice(20));
    expect(screen.getByRole('button', { name: '上一頁' })).toBeEnabled();
    expect(screen.getByText(/搜尋範圍共 21 案；本頁顯示 1 案/)).toBeVisible();
    expect(screen.queryByText(/案期別待確認/)).not.toBeInTheDocument();
    expect(orderLoader.loadAllOrderSummaries).toHaveBeenCalledTimes(3);
    expect(timelineLoader.loadAllCoreStageTimelines).toHaveBeenCalledTimes(3);
    expect(financeAccountingClient.query).toHaveBeenCalledTimes(63);

    generation(ids);
    vi.mocked(timelineLoader.loadAllCoreStageTimelines).mockResolvedValue(OrderCoreStageTimelinePageSchema.parse({
      items: ids.slice(0, 20).map(timeline), stage_counts: Object.fromEntries(CORE_STAGE_CODES.map(code => [code, 0])), substatus_counts: {},
      historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 }, next_cursor: null, etag: digest,
    }));
    view.rerender(<FinanceCaseList onCase={vi.fn()} revision={2} />);
    await loaded();
    expect(rowIds()).toEqual([]);
    expect(screen.getByText(/有 1 案暫時無法確認進度/)).toBeVisible();
    expect(screen.getByText('—')).toBeVisible();
    expect(screen.getByRole('button', { name: '上一頁' })).toBeEnabled();
    expect(screen.queryByText(/搜尋範圍共/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();

    generation(ids);
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await loaded();
    expect(rowIds()).toEqual(ids.slice(20));
    expect(screen.getByRole('button', { name: '上一頁' })).toBeEnabled();
    expect(screen.getByText(/搜尋範圍共 21 案；本頁顯示 1 案/)).toBeVisible();
    expect(screen.queryByText(/暫時無法確認進度/)).not.toBeInTheDocument();
  });

  it('retains the cursor through a refresh and falls back when the final page is formally completed', async () => {
    const ids = Array.from({ length: 21 }, (_, index) => `SYN-P-${String(index + 1).padStart(3, '0')}`);
    generation(ids);
    vi.mocked(financeAccountingClient.query).mockImplementation(async id => accounting(id));
    const view = render(<FinanceCaseList onCase={vi.fn()} />);
    await loaded();
    fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
    expect(rowIds()).toEqual(ids.slice(20));
    view.rerender(<FinanceCaseList onCase={vi.fn()} revision={1} />);
    await loaded();
    expect(rowIds()).toEqual(ids.slice(20));
    vi.mocked(financeAccountingClient.query).mockImplementation(async id => accounting(id, 11000, id === ids[20]));
    view.rerender(<FinanceCaseList onCase={vi.fn()} revision={2} />);
    await loaded();
    await waitFor(() => expect(rowIds()).toEqual(ids.slice(0, 20)));
    expect(screen.getByText(/搜尋範圍共 20 案/)).toBeVisible();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
  });

  it('distinguishes unknown timeline scope from an actually empty result and keeps unknown cases on all', async () => {
    generation(['SYN-P-001']);
    vi.mocked(timelineLoader.loadAllCoreStageTimelines).mockResolvedValue(OrderCoreStageTimelinePageSchema.parse({
      items: [], stage_counts: Object.fromEntries(CORE_STAGE_CODES.map(code => [code, 0])), substatus_counts: {},
      historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 }, next_cursor: null, etag: digest,
    }));
    render(<FinanceCaseList onCase={vi.fn()} />);
    await loaded();
    expect(rowIds()).toEqual([]);
    expect(screen.getByText(/有 1 案暫時無法確認進度/)).toBeVisible();
    expect(financeAccountingClient.query).not.toHaveBeenCalled();
    expect(screen.getByText('—')).toBeVisible();
    expect(screen.getByText(/搜尋結果尚未完整；本頁顯示 0 案/)).toBeVisible();
    expect(screen.queryByText(/搜尋範圍共/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: '所有案件' }));
    expect(rowIds()).toEqual(['SYN-P-001']);
    expect(screen.getByRole('row', { name: /SYN-P-001/ })).toHaveTextContent('帳務來源待確認');
    expect(screen.queryByText(/未列入此清單/)).not.toBeInTheDocument();
    expect(screen.getByText(/搜尋範圍共 1 案；已顯示全部案件/)).toBeVisible();
    fireEvent.change(screen.getByLabelText('時效篩選'), { target: { value: 'action' } });
    expect(rowIds()).toEqual(['SYN-P-001']);
    expect(screen.getByText('—')).toBeVisible();
    expect(screen.getByText(/搜尋結果尚未完整；本頁顯示 1 案/)).toBeVisible();
    expect(screen.queryByText(/搜尋範圍共/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的案件。')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('時效篩選'), { target: { value: 'future' } });
    expect(rowIds()).toEqual([]);
    expect(screen.getByText('—')).toBeVisible();
    expect(screen.queryByText(/搜尋範圍共/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的案件。')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('時效篩選'), { target: { value: 'all' } });
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'deposit' } });
    expect(rowIds()).toEqual([]);
    expect(screen.getByText('—')).toBeVisible();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的案件。')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('目前階段'), { target: { value: 'all' } });
    fireEvent.click(screen.getByRole('tab', { name: '進行中案件' }));
    generation(['SYN-P-001', 'SYN-P-002']);
    vi.mocked(timelineLoader.loadAllCoreStageTimelines).mockResolvedValue(OrderCoreStageTimelinePageSchema.parse({
      items: [timeline('SYN-P-002')], stage_counts: Object.fromEntries(CORE_STAGE_CODES.map(code => [code, 0])), substatus_counts: {},
      historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 }, next_cursor: null, etag: digest,
    }));
    vi.mocked(financeAccountingClient.query).mockImplementation(async id => accounting(id));
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await loaded();
    expect(rowIds()).toEqual(['SYN-P-002']);
    expect(screen.getByText(/有 1 案暫時無法確認進度/)).toBeVisible();
    expect(screen.getByText('—')).toBeVisible();
    expect(screen.getByText(/搜尋結果尚未完整；本頁顯示 1 案/)).toBeVisible();
    generation(['SYN-P-001', 'SYN-P-002']);
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await loaded();
    expect(rowIds()).toEqual(['SYN-P-001', 'SYN-P-002']);
    expect(screen.queryByText(/暫時無法確認進度/)).not.toBeInTheDocument();
    expect(screen.getByText(/搜尋範圍共 2 案；已顯示全部進行中案件/)).toBeVisible();
    const paidStages: NonNullable<CaseAccounting['client_items'][number]['payment_stage']>[] = ['deposit', 'first', 'second'];
    const completedAccounting: CaseAccounting = {
      ...accounting('SYN-P-001'), receivable_ntd: 15000, received_ntd: 15000, remaining_in_ntd: 0,
      customer_amount_ntd: 15000, customer_fully_received: true, ongoing_completed: true, scheme: 'split',
      client_items: paidStages.map((paymentStage, index) => ({
        identity: `synthetic-receivable-${index}`, direction: 'receivable', label: paymentStage,
        party: '合成客戶 SYN-P-001', expected_ntd: 5000, actual_ntd: 5000, remaining_ntd: 0,
        has_payment: true, settled: true, payment_stage: paymentStage, version: '1', due_date: '2000-01-01',
      })),
      collection_progress: { stage: 'scheme', sources_complete: true, expected_ntd: null, received_ntd: null, remaining_ntd: null, due_date: null },
      subsidy_plan: { case_no: 'SYN-P-001', version: 1, events: [
        { version: 1, scheme: 'split', actor: '合成人員', created_at: '2026-01-01T00:00:00Z', source: 'manual' },
      ] },
    };
    const overdueAccounting: CaseAccounting = {
      ...accounting('SYN-P-001'),
      collection_progress: { stage: 'deposit', sources_complete: true, expected_ntd: 5000, received_ntd: 1000, remaining_ntd: 4000, due_date: '2000-01-01' },
    };
    const actionOutcomes: { facts: CaseAccounting; rows: string[]; total: number; state: string }[] = [
      { facts: overdueAccounting, rows: ['SYN-P-001'], total: 1, state: '逾期' },
      { facts: accounting('SYN-P-001'), rows: [], total: 0, state: '未到期' },
      { facts: completedAccounting, rows: [], total: 0, state: '已結清' },
    ];
    for (const outcome of actionOutcomes) {
      cleanup();
      generation(['SYN-P-001']);
      vi.mocked(financeAccountingClient.query).mockClear().mockResolvedValue(outcome.facts);
      vi.mocked(timelineLoader.loadAllCoreStageTimelines).mockResolvedValue(OrderCoreStageTimelinePageSchema.parse({
        items: [], stage_counts: Object.fromEntries(CORE_STAGE_CODES.map(code => [code, 0])), substatus_counts: {},
        historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 }, next_cursor: null, etag: digest,
      }));
      render(<FinanceCaseList onCase={vi.fn()} initialSubTab="all" />);
      await loaded();
      fireEvent.change(screen.getByLabelText('時效篩選'), { target: { value: 'action' } });
      expect(rowIds()).toEqual(['SYN-P-001']);
      expect(financeAccountingClient.query).not.toHaveBeenCalled();
      expect(screen.getByText(/有 1 案暫時無法確認進度/)).toBeVisible();
      expect(screen.getByText('—')).toBeVisible();
      expect(screen.getByText(/搜尋結果尚未完整；本頁顯示 1 案/)).toBeVisible();
      expect(screen.queryByText(/搜尋範圍共/)).not.toBeInTheDocument();
      expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
      expect(screen.queryByText('目前沒有符合條件的案件。')).not.toBeInTheDocument();
      generation(['SYN-P-001']);
      fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
      await loaded();
      expect(financeAccountingClient.query).toHaveBeenCalledWith('SYN-P-001', expect.any(AbortSignal));
      fireEvent.change(screen.getByLabelText('時效篩選'), { target: { value: 'all' } });
      expect(rowIds()).toEqual(['SYN-P-001']);
      expect(screen.getByRole('row', { name: /SYN-P-001/ })).toHaveTextContent(outcome.state);
      fireEvent.change(screen.getByLabelText('時效篩選'), { target: { value: 'action' } });
      expect(rowIds()).toEqual(outcome.rows);
      if (outcome.total === 1) expect(screen.getByRole('row', { name: /SYN-P-001/ })).toHaveTextContent('逾期');
      expect(screen.queryByText(/暫時無法確認進度/)).not.toBeInTheDocument();
      expect(screen.queryByText('—')).not.toBeInTheDocument();
      expect(screen.queryByText(/搜尋結果尚未完整/)).not.toBeInTheDocument();
      expect(screen.getByText(`搜尋範圍共 ${outcome.total} 案；已顯示全部案件`)).toBeVisible();
      if (outcome.total === 0) expect(screen.getByText('目前沒有符合條件的案件。')).toBeVisible();
      else expect(screen.queryByText('目前沒有符合條件的案件。')).not.toBeInTheDocument();
    }
    cleanup();
    generation([]);
    render(<FinanceCaseList onCase={vi.fn()} />);
    await loaded();
    expect(screen.queryByText(/暫時無法確認進度/)).not.toBeInTheDocument();
    expect(screen.getByText('目前沒有符合條件的進行中案件。')).toBeVisible();
    expect(screen.getByText(/搜尋範圍共 0 案/)).toBeVisible();
  });

  it('does not claim a zero count or a complete result when the full source read fails', async () => {
    vi.mocked(orderLoader.loadAllOrderSummaries).mockRejectedValue(new Error('Synthetic owner unavailable'));
    render(<FinanceCaseList onCase={vi.fn()} />);
    await loaded();
    expect(screen.getByRole('alert')).toBeVisible();
    expect(screen.queryByText(/搜尋範圍共/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已顯示全部/)).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
    expect(screen.getByText('—')).toBeVisible();
    expect(rowIds()).toEqual([]);
  });
});

describe('Finance case list progressive owner results', () => {
  it('shows complete rows before the slow owners finish, preserving owner order and incomplete status', async () => {
    render(<FinanceCaseList onCase={vi.fn()} />);
    await started();
    expectIncomplete();
    await act(async () => { pendingCase('SYN-P-003').accounting.resolve(accounting('SYN-P-003', 13000, false, false)); });
    expect(rowIds()).toEqual(['SYN-P-003']);
    expectAmount('SYN-P-003', 'NT$ 13,000');
    expectIncomplete();
    await finish('SYN-P-001', 12000, false, false);
    expect(rowIds()).toEqual(['SYN-P-001', 'SYN-P-003']);
    expectIncomplete();
    await finish('SYN-P-004', 14000);
    await finish('SYN-P-002', 15000);
    await loaded();
    expect(rowIds()).toEqual(cases);
    expect(screen.getByText('4')).toBeVisible();
    expect(screen.getByText(/搜尋範圍共 4 案；已顯示全部/)).toBeVisible();
  });

  it('shows a fast completed row with its successful reminder while another accounting case is pending', async () => {
    const batch = deferred<CasePaymentReminderBatchResult[]>();
    vi.mocked(paymentOverdueReminderClient.cases).mockReturnValue(batch.promise);
    render(<FinanceCaseList onCase={vi.fn()} />);
    await started();
    await waitFor(() => expect(paymentOverdueReminderClient.cases).toHaveBeenCalledTimes(1));
    expect(paymentOverdueReminderClient.cases).toHaveBeenCalledWith(cases, expect.any(AbortSignal));
    await act(async () => {
      batch.resolve(cases.map(case_no => case_no === 'SYN-P-001'
        ? { status: 'success', case_no, notices: [sentNotice] }
        : { status: 'success', case_no, notices: [] }));
    });
    await finish('SYN-P-001', 12000);
    expect(rowIds()).toEqual(['SYN-P-001']);
    const fastRow = screen.getByRole('button', { name: 'SYN-P-001' }).closest('tr');
    if (!fastRow) throw new Error('Missing fast synthetic case');
    expect(within(fastRow).getByText('已發送 2026-01-01 08:00')).toBeVisible();
    expect(rowIds()).not.toContain('SYN-P-002');
    expectIncomplete();
  });

  it('maps a partial batch by case number and keeps successful notices when another case fails', async () => {
    noticeResults.set('SYN-P-001', { status: 'success', case_no: 'SYN-P-001', notices: [sentNotice] });
    noticeResults.set('SYN-P-002', { status: 'error', case_no: 'SYN-P-002', error_code: 'reminder_read_failed' });
    noticeResults.set('SYN-P-003', {
      status: 'success', case_no: 'SYN-P-003',
      notices: [{ ...sentNotice, case_no: 'SYN-P-003', last_sent_at: null }],
    });
    vi.mocked(paymentOverdueReminderClient.cases).mockImplementation(async caseNos => [...caseNos].reverse().map(case_no =>
      noticeResults.get(case_no) ?? { status: 'success', case_no, notices: [] }));
    render(<FinanceCaseList onCase={vi.fn()} />);
    await started();
    for (const id of cases) await finish(id, 11000, id === 'SYN-P-004');
    await loaded();
    expect(paymentOverdueReminderClient.cases).toHaveBeenCalledTimes(1);
    expect(paymentOverdueReminderClient.cases).toHaveBeenCalledWith(cases, expect.any(AbortSignal));
    expect(screen.getByText('已發送 2026-01-01 08:00')).toBeVisible();
    const failedRow = screen.getByRole('button', { name: 'SYN-P-002' }).closest('tr');
    const successfulRow = screen.getByRole('button', { name: 'SYN-P-003' }).closest('tr');
    if (!failedRow || !successfulRow) throw new Error('Missing synthetic reminder rows');
    expect(within(failedRow).getByText('通知紀錄待確認')).toBeVisible();
    expect(within(successfulRow).getByText('尚無成功通知紀錄')).toBeVisible();
  });

  it('keeps reminder rows stale until the batch refresh completes', async () => {
    const view = render(<FinanceCaseList onCase={vi.fn()} />);
    await started();
    for (const id of cases) await finish(id);
    await loaded();
    expect(rowIds()).toEqual(cases);
    generation(['SYN-P-001', 'SYN-P-002', 'SYN-P-003']);
    vi.mocked(financeAccountingClient.query).mockClear();
    view.rerender(<FinanceCaseList onCase={vi.fn()} revision={1} />);
    await started('SYN-P-003');
    expectAmount('SYN-P-002', 'NT$ 11,000');
    expectStale('SYN-P-001', true);
    expectStale('SYN-P-002', true);
    await finish('SYN-P-001', 21000);
    expectAmount('SYN-P-001', 'NT$ 21,000');
    expectStale('SYN-P-001', false);
    expectStale('SYN-P-002', true);
    expectAmount('SYN-P-002', 'NT$ 11,000');
    expectIncomplete();
    await finish('SYN-P-002', 22000);
    await finish('SYN-P-003', 23000, true);
    await loaded();
    expect(rowIds()).toEqual(['SYN-P-001', 'SYN-P-002']);
    expectAmount('SYN-P-001', 'NT$ 21,000');
    expectAmount('SYN-P-002', 'NT$ 22,000');
    expect(screen.queryByText(staleText)).not.toBeInTheDocument();
    expect(screen.getByText(/搜尋範圍共 2 案；已顯示全部/)).toBeVisible();
  });

  it.each(['revision', 'search'])('ignores late owner resolutions after partial publication and a %s change', async change => {
    const view = render(<FinanceCaseList onCase={vi.fn()} />);
    await started();
    const firstSignal = vi.mocked(financeAccountingClient.query).mock.calls[0]?.[1];
    const oldPending = pending;
    await finish('SYN-P-003', 13000, false, false);
    expect(rowIds()).toEqual(['SYN-P-003']);
    generation(['SYN-P-001']);
    vi.mocked(financeAccountingClient.query).mockClear();
    if (change === 'revision') {
      view.rerender(<FinanceCaseList onCase={vi.fn()} revision={1} />);
    } else {
      const input = screen.getByRole('textbox', { name: '搜尋案件或對象' });
      fireEvent.change(input, { target: { value: 'SYN-P-001' } });
      const form = input.closest('form');
      if (!form) throw new Error('Missing case search form');
      fireEvent.submit(form);
    }
    await started('SYN-P-001');
    expect(firstSignal?.aborted).toBe(true);
    await finish('SYN-P-001', 31000);
    await loaded();
    expect(rowIds()).toEqual(['SYN-P-001']);
    expectAmount('SYN-P-001', 'NT$ 31,000');
    await act(async () => {
      for (const [id, value] of oldPending) {
        value.accounting.resolve(accounting(id, 99000));
      }
    });
    expect(rowIds()).toEqual(['SYN-P-001']);
    expectAmount('SYN-P-001', 'NT$ 31,000');
    expect(screen.queryByText('NT$ 99,000')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByText(/搜尋範圍共 1 案；已顯示全部/)).toBeVisible();
  });


  it.each(['accounting', 'notices'])('does not reuse successful sensitive %s data after refresh denies that owner', async owner => {
    noticeResults.set('SYN-P-001', {
      status: 'success', case_no: 'SYN-P-001', notices: [{
        ...sentNotice, can_send: true,
        payment: { case_no: 'SYN-P-001', payment_stage: 'deposit', obligation_identity: 'synthetic-deposit',
          projection_version: 1, obligation_event_id: 1, due_date: '2099-12-31', remaining_amount_ntd: 4000 },
      }],
    });
    const view = render(<FinanceCaseList onCase={vi.fn()} />);
    await started();
    for (const id of cases) await finish(id, 41000, id === 'SYN-P-004');
    await loaded();
    expect(screen.getByText('已發送 2026-01-01 08:00')).toBeVisible();
    expect(screen.getByRole('button', { name: '發出提醒' })).toBeVisible();
    expectAmount('SYN-P-001', 'NT$ 41,000');
    expect(rowIds()).not.toContain('SYN-P-004');
    generation();
    if (owner === 'notices') noticeResults.set('SYN-P-001', { status: 'error', case_no: 'SYN-P-001', error_code: 'reminder_read_failed' });
    vi.mocked(financeAccountingClient.query).mockClear();
    view.rerender(<FinanceCaseList onCase={vi.fn()} revision={1} />);
    await started();
    expect(rowIds()).not.toContain('SYN-P-004');
    const value = pendingCase('SYN-P-001');
    await act(async () => {
      const denied = new ApiHttpError(403, 'FORBIDDEN', 'Synthetic access revoked');
      if (owner === 'accounting') value.accounting.reject(denied);
      else value.accounting.resolve(accounting('SYN-P-001', 51000));
    });
    for (const id of cases.slice(1)) await finish(id, 51000, id === 'SYN-P-004');
    const row = screen.getByRole('button', { name: 'SYN-P-001' }).closest('tr');
    if (!row) throw new Error('Missing denied case');
    expect(within(row).queryByText('NT$ 41,000')).not.toBeInTheDocument();
    expect(within(row).getByText(owner === 'accounting' ? '帳務來源待確認' : '通知紀錄待確認')).toBeVisible();
    expect(within(row).queryByText('尚無成功通知紀錄')).not.toBeInTheDocument();
    expect(within(row).queryByText(/已發送/)).not.toBeInTheDocument();
    expect(within(row).queryByRole('button', { name: '發出提醒' })).not.toBeInTheDocument();
    await loaded();
    expect(rowIds()).not.toContain('SYN-P-004');
    expect(screen.queryByText(staleText)).not.toBeInTheDocument();
  });

  it.each(['orders', 'timelines'])('hides previously visible sensitive rows when the refreshed %s owner denies access', async owner => {
    const view = render(<FinanceCaseList onCase={vi.fn()} />);
    await started();
    for (const id of cases) await finish(id, 41000);
    await loaded();
    expectAmount('SYN-P-001', 'NT$ 41,000');
    generation();
    const denied = new ApiHttpError(403, 'FORBIDDEN', 'Synthetic access revoked');
    if (owner === 'orders') vi.mocked(orderLoader.loadAllOrderSummaries).mockRejectedValueOnce(denied);
    else vi.mocked(timelineLoader.loadAllCoreStageTimelines).mockRejectedValueOnce(denied);
    view.rerender(<FinanceCaseList onCase={vi.fn()} revision={1} />);
    expect(await screen.findByRole('alert')).toBeVisible();
    await loaded();
    expect(rowIds()).toEqual([]);
    expect(screen.queryByText('NT$ 41,000')).not.toBeInTheDocument();
    expect(screen.queryByText('目前沒有符合條件的進行中案件。')).not.toBeInTheDocument();
  });
});
