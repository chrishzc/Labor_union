import { readFileSync } from 'node:fs';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest';
import { z } from 'zod';
import { sessionClient } from '../../api/auth/session_client';
import {
  ActualStartApplyPayloadSchema,
  ActualStartPreviewPayloadSchema,
  orderActualStartClient,
} from '../../api/orders/order_actual_start_client';
import {
  OrderTermsApplyPayloadSchema,
  OrderTermsPreviewPayloadSchema,
  orderTermsMutationClient,
} from '../../api/orders/order_terms_mutation_client';
import { ordersQueryClient } from '../../api/orders/order_query_client';
import {
  officialServiceDateCorrectionClient,
  OfficialServiceDateQuerySchema,
  OfficialServiceDateReceiptSchema,
} from '../../api/orders/official_service_date_correction_client';
import { assignmentPlanMutationClient } from '../../api/scheduling/assignment_plan_mutation_client';
import { GlobalTypedErrorResponseSchema } from '../../api/shared/typed_errors';
import { OrderActualStartPanel } from '../../components/OrderActualStartPanel';
import { OrderOfficialDateCorrectionPanel } from '../../components/OrderOfficialDateCorrectionPanel';
import { OrderTermsMutationPanel } from '../../components/OrderTermsMutationPanel';

const exchangeSchema = z.strictObject({
  schema_version: z.literal(1),
  run_id: z.string().min(1),
  commit: z.string().regex(/^[a-f0-9]{40}$/),
  cases: z.record(z.string(), z.strictObject({
    method: z.enum(['GET', 'POST']),
    path: z.string().startsWith('/api/'),
    request_json: z.unknown(),
    status: z.number().int().min(200).max(599),
    headers: z.record(z.string(), z.string()),
    raw_body: z.string().min(1),
  })),
});
type Exchange = z.infer<typeof exchangeSchema>;
type RecordedResponse = Exchange['cases'][string];
let evidence: Exchange;

beforeAll(() => {
  const { ORDERS_EXCHANGE_PATH, ORDERS_EXCHANGE_RUN_ID, ORDERS_EXCHANGE_COMMIT } = process.env;
  if (!ORDERS_EXCHANGE_PATH || !ORDERS_EXCHANGE_RUN_ID || !ORDERS_EXCHANGE_COMMIT) {
    throw new Error('Generate the order HTTP exchanges on disposable MySQL in this run before running Vitest.');
  }
  evidence = exchangeSchema.parse(JSON.parse(readFileSync(ORDERS_EXCHANGE_PATH, 'utf8')));
  expect(evidence.run_id).toBe(ORDERS_EXCHANGE_RUN_ID);
  expect(evidence.commit).toBe(ORDERS_EXCHANGE_COMMIT);
});

beforeEach(() => {
  vi.spyOn(sessionClient, 'getToken').mockReturnValue('disposable-order-exchange');
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function entry(name: string, status: number): RecordedResponse {
  const recorded = evidence.cases[name];
  if (!recorded) throw new Error(`Missing same-run HTTP exchange: ${name}`);
  expect(recorded.status, name).toBe(status);
  expect(recorded.headers['content-type'], name).toContain('application/json');
  return recorded;
}

function caseFrom(recorded: RecordedResponse): string {
  const result = recorded.path.match(/^\/api\/v1\/orders\/([^/]+)\//)?.[1];
  if (!result) throw new Error(`Order case missing from recorded path: ${recorded.path}`);
  return decodeURIComponent(result);
}

function replay(...rows: { response: RecordedResponse; request?: RecordedResponse }[]) {
  const queue = [...rows];
  const visited: string[] = [];
  const mismatches: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    try {
      const next = queue.shift();
      if (!next) throw new Error(`Unexpected HTTP request after replay ended: ${String(input)}`);
      const expected = next.request ?? next.response;
      expect(String(input)).toBe(expected.path);
      expect(init?.method ?? 'GET').toBe(expected.method);
      if (expected.request_json !== null) {
        expect(typeof init?.body).toBe('string');
        expect(JSON.parse(String(init?.body))).toEqual(expected.request_json);
      }
      visited.push(expected.path);
      return new Response(next.response.raw_body, { status: next.response.status, headers: next.response.headers });
    } catch (error) {
      mismatches.push(error);
      throw error;
    }
  }));
  return { visited, assertConsumed: () => {
    expect(mismatches).toEqual([]);
    expect(queue).toHaveLength(0);
  } };
}

it.each(['date_only', 'reschedule'] as const)('decodes real Actual Start %s writes and reads back the same order', async operation => {
  const before = entry(`actual_${operation}_query`, 200);
  const preview = entry(`actual_${operation}_preview`, 200);
  const apply = entry(`actual_${operation}_apply`, 200);
  const readback = entry(`actual_${operation}_readback`, 200);
  const fixture = replay({ response: before }, { response: preview }, { response: apply }, { response: readback });
  const caseNo = caseFrom(before);
  const next = ActualStartPreviewPayloadSchema.parse(preview.request_json);
  const original = await ordersQueryClient.getActualStart(caseNo);
  const plan = await orderActualStartClient.preview(caseNo, next);
  expect(plan.operation).toBe(operation);
  if (operation === 'reschedule') expect(plan.accounting_freeze_reminder).toBeTruthy();
  const receipt = await orderActualStartClient.apply(
    caseNo, ActualStartApplyPayloadSchema.parse(apply.request_json), { idempotencyKey: `frontend-${operation}-exchange` },
  );
  expect(receipt.operation).toBe(operation);
  const persisted = await ordersQueryClient.getActualStart(caseNo);
  expect(persisted.order_version).toBeGreaterThan(original.order_version);
  expect(persisted.current_actual_start_date).toBe(next.new_actual_start_date);
  expect(persisted.planned_start_date).toBe(original.planned_start_date);
  fixture.assertConsumed();
});

it('renders the freeze warning from the initial real Actual Start reschedule preview', async () => {
  const query = entry('actual_reschedule_query', 200);
  const preview = entry('actual_reschedule_panel_preview', 200);
  const plan = ActualStartPreviewPayloadSchema.parse(preview.request_json);
  const holidays = entry('actual_reschedule_panel_holidays', 200);
  const fixture = replay({ response: query }, { response: preview }, { response: holidays });
  const { data } = z.object({ data: z.object({ accounting_freeze_reminder: z.string().min(1) }) })
    .parse(JSON.parse(preview.raw_body));
  render(<OrderActualStartPanel caseNo={caseFrom(query)} autoLoad />);
  const dateInput = await screen.findByLabelText('更正實際開始日期');
  fireEvent.change(dateInput, { target: { value: plan.new_actual_start_date } });
  fireEvent.click(screen.getByRole('button', { name: '預覽日期與逐段排班' }));
  expect(await screen.findByText(data.accounting_freeze_reminder)).toBeVisible();
  await waitFor(fixture.assertConsumed);
});

it('decodes a real Order Terms rejection and then a successful preview, write and readback', async () => {
  const q = entry('terms_query', 200);
  const rejection = entry('terms_rejected', 422);
  const preview = entry('terms_preview', 200);
  const apply = entry('terms_apply', 200);
  const readback = entry('terms_readback', 200);
  const fixture = replay({ response: q }, { response: rejection }, { response: preview }, { response: apply }, { response: readback });
  const caseNo = caseFrom(q);
  const original = await orderTermsMutationClient.query(caseNo);
  const denied = GlobalTypedErrorResponseSchema.parse(JSON.parse(rejection.raw_body)).detail.error;
  await expect(orderTermsMutationClient.preview(caseNo, OrderTermsPreviewPayloadSchema.parse(rejection.request_json)))
    .rejects.toMatchObject({ code: denied.code, status: 422 });
  const proposed = OrderTermsPreviewPayloadSchema.parse(preview.request_json);
  const plan = await orderTermsMutationClient.preview(caseNo, proposed);
  const payload = OrderTermsApplyPayloadSchema.parse(apply.request_json);
  expect(payload.preview_fingerprint).toBe(plan.preview_fingerprint);
  await orderTermsMutationClient.apply(caseNo, payload, { idempotencyKey: 'frontend-terms-exchange' });
  const persisted = await orderTermsMutationClient.query(caseNo);
  expect(persisted.order_version).toBeGreaterThan(original.order_version);
  expect(persisted.terms).toMatchObject(proposed.proposed_terms);
  fixture.assertConsumed();
});

it('displays successful Order Terms saving only after the real readback', async () => {
  const q = entry('terms_query', 200);
  const preview = entry('terms_preview', 200);
  const apply = entry('terms_apply', 200);
  const readback = entry('terms_readback', 200);
  const first = replay({ response: q });
  const caseNo = caseFrom(q);
  const query = await orderTermsMutationClient.query(caseNo);
  first.assertConsumed();
  const fixture = replay({ response: preview }, { response: apply }, { response: readback });
  const { service_time, service_hours_per_day } = OrderTermsPreviewPayloadSchema.parse(preview.request_json).proposed_terms;
  render(<OrderTermsMutationPanel caseNo={caseNo} query={query} />);
  fireEvent.click(screen.getByRole('button', { name: '展開調整' }));
  fireEvent.change(screen.getByLabelText('每日開始時間'), { target: { value: service_time.start_time?.slice(0, 5) } });
  fireEvent.change(screen.getByLabelText('每日結束時間'), { target: { value: service_time.end_time?.slice(0, 5) } });
  fireEvent.change(screen.getByLabelText('每日服務時數'), { target: { value: String(service_hours_per_day) } });
  fireEvent.click(screen.getByRole('button', { name: '儲存服務條件' }));
  expect(await screen.findByText(/服務條件已儲存並重新讀取確認/)).toBeVisible();
  fixture.assertConsumed();
});

it('renders the real Terms rejection and does not send Apply', async () => {
  const q = entry('terms_query', 200);
  const rejected = entry('terms_rejected', 422);
  const first = replay({ response: q });
  const caseNo = caseFrom(q);
  const query = await orderTermsMutationClient.query(caseNo);
  first.assertConsumed();
  const fixture = replay({ response: rejected });
  const expected = GlobalTypedErrorResponseSchema.parse(JSON.parse(rejected.raw_body)).detail.error;
  render(<OrderTermsMutationPanel caseNo={caseNo} query={query} />);
  fireEvent.click(screen.getByRole('button', { name: '展開調整' }));
  fireEvent.change(screen.getByLabelText('每日開始時間'), { target: { value: '' } });
  fireEvent.change(screen.getByLabelText('每日結束時間'), { target: { value: '' } });
  fireEvent.click(screen.getByRole('button', { name: '儲存服務條件' }));
  expect(await screen.findByText(text => text.includes(expected.code))).toBeVisible();
  expect(screen.queryByRole('button', { name: '重播同一筆條款提交' })).not.toBeInTheDocument();
  fixture.assertConsumed();
});

it('shows unmapped backend message, field details and blockers without resending', async () => {
  const q = entry('terms_query', 200);
  const valid = entry('terms_preview', 200);
  const probe = entry('typed_rejection', 422);
  const initial = replay({ response: q });
  const caseNo = caseFrom(q);
  const query = await orderTermsMutationClient.query(caseNo);
  initial.assertConsumed();
  const fixture = replay({ request: valid, response: probe });
  const { service_time, service_hours_per_day } = OrderTermsPreviewPayloadSchema.parse(valid.request_json).proposed_terms;
  const expected = GlobalTypedErrorResponseSchema.parse(JSON.parse(probe.raw_body)).detail.error;
  render(<OrderTermsMutationPanel caseNo={caseNo} query={query} />);
  fireEvent.click(screen.getByRole('button', { name: '展開調整' }));
  fireEvent.change(screen.getByLabelText('每日開始時間'), { target: { value: service_time.start_time?.slice(0, 5) } });
  fireEvent.change(screen.getByLabelText('每日結束時間'), { target: { value: service_time.end_time?.slice(0, 5) } });
  fireEvent.change(screen.getByLabelText('每日服務時數'), { target: { value: String(service_hours_per_day) } });
  fireEvent.click(screen.getByRole('button', { name: '儲存服務條件' }));
  expect(await screen.findByText(text => text.includes(expected.message) && text.includes(expected.code))).toBeVisible();
  for (const field of expected.field_errors) {
    expect(screen.getByText(text => text.includes(field.field) && text.includes(field.message))).toBeVisible();
  }
  for (const blocker of expected.domain_blockers) {
    expect(screen.getByText(text => text.includes(blocker))).toBeVisible();
  }
  expect(fixture.visited).toEqual([valid.path]);
  fixture.assertConsumed();
});

it('decodes real Assignment Plan preview and treats HTTP 202 as job acceptance only', async () => {
  const preview = entry('assignment_preview', 200);
  const apply = entry('assignment_apply', 202);
  const original = entry('assignment_query', 200);
  const readback = entry('assignment_queued_readback', 200);
  const fixture = replay({ response: original }, { response: preview }, { response: apply }, { response: readback });
  const caseNo = caseFrom(preview);
  const { segments } = z.object({ segments: z.array(z.object({
    staff_id: z.number().int().positive(),
    assigned_start_date: z.string(),
    assigned_end_date: z.string(),
    official_service_dates: z.array(z.string()),
  })) }).parse(preview.request_json);
  const prior = await ordersQueryClient.getAssignmentPlan(caseNo);
  const plan = await assignmentPlanMutationClient.preview(caseNo, segments);
  expect(plan.cancelled_assignment_ids).not.toHaveLength(0);
  const accepted = await assignmentPlanMutationClient.apply(caseNo, segments, plan, '', {
    idempotencyKey: 'frontend-assignment-exchange', correlationId: 'frontend-assignment-exchange',
  });
  expect(accepted.status_url).toBe(`/api/v1/jobs/${accepted.job_id}`);
  expect(await ordersQueryClient.getAssignmentPlan(caseNo)).toEqual(prior);
  fixture.assertConsumed();
});

it('decodes real official date correction and finds the persisted result through the official read', async () => {
  const before = entry('official_query', 200);
  const preview = entry('official_preview', 200);
  const apply = entry('official_apply', 200);
  const readback = entry('official_readback', 200);
  const fixture = replay({ response: before }, { response: preview }, { response: apply }, { response: readback });
  const caseNo = caseFrom(preview);
  const { assignments } = z.object({ assignments: z.array(z.object({
    assignment_id: z.number().int().positive(),
    service_dates: z.array(z.string()),
  })) }).parse(preview.request_json);
  const { reason } = z.object({ reason: z.string() }).parse(apply.request_json);
  const original = await officialServiceDateCorrectionClient.query(caseNo);
  const plan = await officialServiceDateCorrectionClient.preview(caseNo, assignments);
  const receipt = await officialServiceDateCorrectionClient.apply(caseNo, plan, reason, 'frontend-official-exchange');
  const persisted = await officialServiceDateCorrectionClient.query(caseNo);
  expect(receipt.order_version).toBeGreaterThan(original.order_version);
  expect(receipt.accounting_freeze_reminder).toContain('帳務未自動重算');
  expect(persisted.generation_id).toBe(receipt.generation_id);
  expect(persisted.assignments.map(({ assignment_id, service_dates }) => ({ assignment_id, service_dates })))
    .toEqual(receipt.effective_assignments);
  expect(persisted.assignments.map(({ service_dates }) => service_dates))
    .toEqual(assignments.map(({ service_dates }) => service_dates));
  fixture.assertConsumed();
});

it('shows the same-run official correction freeze reminder only after the persisted schedule is read', async () => {
  const auxiliary = entry('official_service_dates_auxiliary', 200);
  const before = entry('official_query', 200);
  const holidays = entry('official_panel_holidays', 200);
  const preview = entry('official_preview', 200);
  const apply = entry('official_apply', 200);
  const readback = entry('official_readback', 200);
  // Return the captured pre-write read once to model a stale projection, then
  // use the actual persisted read. Neither response body is built by the test.
  const fixture = replay(
    { response: auxiliary }, { response: before }, { response: holidays },
    { response: preview }, { response: apply },
    { response: before }, { response: readback },
  );
  const original = z.object({ data: OfficialServiceDateQuerySchema }).parse(JSON.parse(before.raw_body)).data;
  const receipt = z.object({ data: OfficialServiceDateReceiptSchema }).parse(JSON.parse(apply.raw_body)).data;
  const { assignments } = z.object({ assignments: z.tuple([z.object({
    assignment_id: z.number().int().positive(),
    service_dates: z.array(z.string()),
  })]) }).parse(preview.request_json);
  const { reason } = z.object({ reason: z.string() }).parse(apply.request_json);
  expect(original.assignments).toHaveLength(1);
  expect(original.assignments[0].assignment_id).toBe(assignments[0].assignment_id);
  const beforeDates = original.assignments[0].service_dates;
  const nextDates = assignments[0].service_dates;
  const removed = beforeDates.filter(date => !nextDates.includes(date));
  const added = nextDates.filter(date => !beforeDates.includes(date));
  expect(removed).toHaveLength(1);
  expect(added).toHaveLength(1);
  const reminder = z.string().min(1).parse(receipt.accounting_freeze_reminder);
  const onObserved = vi.fn();
  render(<OrderOfficialDateCorrectionPanel caseNo={caseFrom(before)} onObserved={onObserved} />);
  fireEvent.click(await screen.findByRole('button', { name: `服務日期 ${removed[0]}` }));
  fireEvent.click(screen.getByRole('button', { name: `服務日期 ${added[0]}` }));
  fireEvent.change(screen.getByLabelText('更正原因（選填）'), { target: { value: reason } });
  fireEvent.click(screen.getByRole('button', { name: '儲存更正' }));

  const retry = await screen.findByRole('button', { name: '只重新讀取更正結果' });
  expect(screen.queryByText(text => text.includes(reminder))).not.toBeInTheDocument();
  expect(onObserved).not.toHaveBeenCalled();
  fireEvent.click(retry);
  expect(await screen.findByText(text => text.includes(reminder))).toBeVisible();
  expect(screen.getByRole('button', { name: `服務日期 ${added[0]}` })).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByRole('button', { name: `服務日期 ${removed[0]}` })).toHaveAttribute('aria-pressed', 'false');
  expect(onObserved).toHaveBeenCalledTimes(1);
  expect(fixture.visited.filter(path => path === apply.path)).toHaveLength(1);
  fixture.assertConsumed();
});
