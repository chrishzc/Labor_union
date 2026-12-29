/**
 * File: order_terms_mutation_client.ts
 * Description: 嚴格解碼 Orders Terms Query／Preview／Apply，並保存 fresh version 與冪等標頭契約。
 */
import { z } from 'zod';
import { FullSubsidyCashSettlementSchema } from '../client_finance/full_subsidy_cash_settlement';
import { notifyCaseAccountingChanged } from '../shared/case_accounting_changes';
import { sessionClient } from '../auth/session_client';
import { decodePayload } from '../shared/runtime_decoder';
import { transport, type RequestOptions } from '../shared/transport';
import { ApiHttpError } from '../shared/typed_errors';
import { decodeMutationError } from './order_mutation_errors';
import { AdjustedServiceSourceDaySchema, OrderServiceModeSchema } from './order_query_schemas';
import { MatchingPlanSyncSchema, MatchingPlanSyncPayloadSchema, type MatchingPlanSync, type MatchingPlanSyncPayload } from './matching_plan_sync_schemas';
import { OrderedPricingChoiceSchema, OrderedPricingOptionSchema, ServiceDayQuotaSchema } from './ordered_pricing_schemas';

const DateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
const TimeSchema = z.string().regex(/^\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$/);
const FingerprintSchema = z.string().regex(/^[0-9a-f]{64}$/);
const VersionSchema = z.number().int().nonnegative();

const NullableServiceTimeSchema = z.strictObject({
  start_time: TimeSchema.nullable(),
  end_time: TimeSchema.nullable(),
  end_day_offset: z.number().int().min(0).max(1).nullable(),
}).superRefine((value, context) => {
  const count = [value.start_time, value.end_time, value.end_day_offset]
    .filter((item) => item !== null).length;
  if (count !== 0 && count !== 3) {
    context.addIssue({ code: z.ZodIssueCode.custom, message: '服務時段三欄必須全空或全有。' });
  }
});

export const OrderTermsInputSchema = z.strictObject({
  planned_start_date: DateSchema,
  service_days: z.number().int().positive(),
  service_hours_per_day: z.number().positive().max(24).multipleOf(0.5),
  requires_cooking: z.boolean().nullable(),
  floor_fee_ntd: z.number().int().nonnegative(),
  service_time: NullableServiceTimeSchema,
  ordered_pricing_choices: z.array(OrderedPricingChoiceSchema).optional(),
});

export const OrderTermsViewSchema = z.strictObject({
  planned_start_date: DateSchema,
  service_days: z.number().int().positive(),
  service_hours_per_day: z.number().positive().max(24).multipleOf(0.5),
  requires_cooking: z.boolean().nullable(),
  floor_fee_ntd: z.number().int().nonnegative(),
  service_time: NullableServiceTimeSchema,
  service_day_quotas: z.array(ServiceDayQuotaSchema).optional(),
  ordered_pricing_choices: z.array(OrderedPricingChoiceSchema).optional(),
});

export const OrderTermsQuerySchema = z.strictObject({
  case_no: z.string().min(1),
  order_version: VersionSchema,
  scheduling_version: VersionSchema,
  scheduling_generation: VersionSchema,
  client_finance_version: VersionSchema.nullable(),
  payroll_version: VersionSchema.nullable(),
  service_data_locked: z.boolean(),
  service_quantity_lock_reason: z.enum(['service_started', 'service_started_replacement_blocked']).nullish(),
  actual_start_date: DateSchema.nullish(),
  service_mode: OrderServiceModeSchema.nullish(),
  floor_fee_correction_available: z.boolean().optional(),
  historical_terms_correction_available: z.boolean().optional(),
  historical_accounting_pending: z.array(z.string().min(1)).optional(),
  terms: OrderTermsViewSchema,
  ordered_pricing_options: z.array(OrderedPricingOptionSchema).optional(),
  matching_plan_sync: MatchingPlanSyncSchema.nullish(),
  adjusted_service_source_days: z.array(AdjustedServiceSourceDaySchema).nullish(),
  adjusted_service_source_days_required: z.boolean().optional(),
  confirmed_service_dates: z.array(DateSchema).optional(),
  confirmed_service_date_version: VersionSchema.nullable().optional(),
  assignments: z.array(z.strictObject({
    assignment_id: z.number().int().positive(), staff_id: z.number().int().positive(),
    service_days: z.number().int().positive(), service_dates: z.array(DateSchema).optional(),
  })).optional(),
});

export const OrderTermsPreviewSchema = z.strictObject({
  before: OrderTermsViewSchema,
  after: OrderTermsViewSchema,
  order_version: VersionSchema,
  scheduling_version: VersionSchema,
  scheduling_generation: VersionSchema,
  client_finance_version: VersionSchema.nullable(),
  payroll_version: VersionSchema.nullable(),
  scheduling: z.record(z.string(), z.unknown()),
  client_finance_impact: z.looseObject({ full_subsidy_cash_settlement: FullSubsidyCashSettlementSchema.nullish() }).nullable(),
  payroll_impact: z.record(z.string(), z.unknown()).nullable(),
  historical_accounting_pending: z.array(z.string().min(1)).optional(),
  lifecycle_impact: z.record(z.string(), z.unknown()),
  requires_formal_apply: z.boolean(),
  preview_fingerprint: FingerprintSchema,
  accounting_freeze_reminder: z.string().nullable().optional(),
});

export const OrderTermsReceiptSchema = z.strictObject({
  case_no: z.string().min(1),
  order_version: VersionSchema,
  scheduling_version: VersionSchema,
  scheduling_generation: VersionSchema,
  client_finance_version: VersionSchema.nullable(),
  payroll_version: VersionSchema.nullable(),
  lifecycle_status: z.string().min(1),
  service_data_lock_formed: z.boolean(),
  cancelled_assignment_ids: z.array(z.number().int().positive()),
  created_assignment_keys: z.array(z.string().min(1)),
  official_service_day_count: z.number().int().nonnegative(),
  official_service_hours: z.number().nonnegative().multipleOf(0.5),
  preview_fingerprint: FingerprintSchema,
  accounting_freeze_reminder: z.string().nullable().optional(),
  matching_plan_sync: MatchingPlanSyncSchema.nullish(),
});

export const OrderTermsPreviewPayloadSchema = z.strictObject({
  proposed_terms: OrderTermsInputSchema,
  floor_fee_correction: z.boolean().optional(),
  allow_started_service_change: z.boolean().optional(),
  replacement_service_dates: z.array(DateSchema).optional(),
  replacement_allocations: z.array(z.strictObject({
    assignment_id: z.number().int().positive(),
    service_days: z.number().int().positive(),
    service_dates: z.array(DateSchema).optional(),
  })).optional(),
});

export const OrderTermsApplyPayloadSchema = OrderTermsPreviewPayloadSchema.extend({
  expected_order_version: VersionSchema,
  expected_scheduling_version: VersionSchema,
  expected_client_finance_version: VersionSchema.nullable(),
  expected_payroll_version: VersionSchema.nullable(),
  preview_fingerprint: FingerprintSchema,
  requires_formal_apply: z.boolean(),
  reason: z.string().trim().max(500).optional(),
}).strict();

export type OrderTermsQuery = z.infer<typeof OrderTermsQuerySchema>;
export type OrderTermsPreview = z.infer<typeof OrderTermsPreviewSchema>;
export type OrderTermsReceipt = z.infer<typeof OrderTermsReceiptSchema>;
export type OrderTermsPreviewPayload = z.infer<typeof OrderTermsPreviewPayloadSchema>;
export type OrderTermsApplyPayload = z.infer<typeof OrderTermsApplyPayloadSchema>;

export interface OrderTermsRequestOptions {
  correlationId?: string;
  signal?: AbortSignal;
  timeoutMs?: number;
  headers?: Record<string, string>;
}

export interface OrderTermsApplyOptions extends OrderTermsRequestOptions {
  idempotencyKey?: string;
}

const envelope = <T>(schema: z.ZodType<T>) => z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: schema,
  error: z.string().nullable(),
});

function caseIdentity(caseNo: string): string {
  const value = caseNo.trim();
  if (!value || value.length > 50) throw new Error('案件編號必須為 1 至 50 字元。');
  return value;
}

function commandKey(value: unknown): string {
  if (typeof value !== 'string' || !value.trim() || value.trim().length > 191) {
    throw new Error('Idempotency-Key 必須為 1 至 191 字元。');
  }
  return value.trim();
}

function options(
  source?: OrderTermsRequestOptions,
  requiredHeaders?: Record<string, string>,
): RequestOptions {
  const token = sessionClient.getToken();
  return {
    signal: source?.signal,
    timeoutMs: source?.timeoutMs,
    ...(token ? { token } : {}),
    headers: { ...source?.headers, ...requiredHeaders },
  };
}

function decode<T>(schema: z.ZodType<T>, raw: unknown): T {
  const result = decodePayload(envelope<T>(schema), raw);
  if (!result.success) {
    throw new ApiHttpError(
      400, 'ORDERS_TERMS_BUSINESS_ERROR', result.error ?? result.message, false, raw,
    );
  }
  return result.data;
}

async function run<T>(caseNo: string, endpoint: string, operation: () => Promise<T>): Promise<T> {
  try {
    return await operation();
  } catch (error) {
    throw decodeMutationError(error, { caseNo, endpoint });
  }
}

export const orderTermsMutationClient = {
  async query(caseNo: string, source?: OrderTermsRequestOptions): Promise<OrderTermsQuery> {
    const canonical = caseIdentity(caseNo);
    const endpoint = `/api/v1/orders/${encodeURIComponent(canonical)}/terms`;
    return run(canonical, endpoint, async () => {
      const result = decode(
        OrderTermsQuerySchema,
        await transport.get(endpoint, options(source)),
      );
      if (result.case_no !== canonical) throw new Error('訂單條款案件識別不一致。');
      return result;
    });
  },

  async syncMatchingPlan(
    caseNo: string,
    payload: MatchingPlanSyncPayload,
    source: OrderTermsApplyOptions & { idempotencyKey: string },
  ): Promise<MatchingPlanSync> {
    const canonical = caseIdentity(caseNo);
    const parsed = MatchingPlanSyncPayloadSchema.parse(payload);
    const endpoint = `/api/v1/orders/${encodeURIComponent(canonical)}/terms/sync-matching-plan`;
    return run(canonical, endpoint, async () => decode(
      MatchingPlanSyncSchema,
      await transport.post(endpoint, parsed, options(source, {
        'Idempotency-Key': commandKey(source.idempotencyKey),
        'X-Correlation-ID': source.correlationId ?? `orders-matching-plan-sync-${canonical}-${Date.now()}`,
      })),
    ));
  },

  async preview(
    caseNo: string,
    payload: OrderTermsPreviewPayload,
    source?: OrderTermsRequestOptions,
  ): Promise<OrderTermsPreview> {
    const canonical = caseIdentity(caseNo);
    const parsed = OrderTermsPreviewPayloadSchema.parse(payload);
    const endpoint = `/api/v1/orders/${encodeURIComponent(canonical)}/terms/preview`;
    const correlation = source?.correlationId
      ?? `orders-terms-preview-${canonical}-${Date.now()}`;
    return run(canonical, endpoint, async () => decode(
      OrderTermsPreviewSchema,
      await transport.post(
        endpoint,
        parsed,
        options(source, { 'X-Correlation-ID': correlation }),
      ),
    ));
  },

  async apply(
    caseNo: string,
    payload: OrderTermsApplyPayload,
    source: OrderTermsApplyOptions,
  ): Promise<OrderTermsReceipt> {
    const canonical = caseIdentity(caseNo);
    const parsed = OrderTermsApplyPayloadSchema.parse(payload);
    const key = source?.idempotencyKey === undefined
      ? undefined
      : commandKey(source.idempotencyKey);
    const endpoint = `/api/v1/orders/${encodeURIComponent(canonical)}/terms/apply`;
    const correlation = source?.correlationId
      ?? `orders-terms-apply-${canonical}-${Date.now()}`;
    return run(canonical, endpoint, async () => {
      const result = decode(OrderTermsReceiptSchema, await transport.post(
        endpoint,
        parsed,
        options(source, {
          'X-Correlation-ID': correlation,
          ...(key ? { 'Idempotency-Key': key } : {}),
        }),
      ));
      if (result.case_no !== canonical) throw new Error('訂單條款收據案件識別不一致。');
      notifyCaseAccountingChanged(canonical);
      return result;
    });
  },
};
