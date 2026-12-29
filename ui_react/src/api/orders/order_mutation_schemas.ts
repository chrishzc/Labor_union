/**
 * File: order_mutation_schemas.ts
 * Description: 嚴格對齊後端 Phase 2B Orders 安全變更端點之 Zod 解碼器，禁止寬鬆型別與預設值。
 */
import { z } from 'zod';
import { MatchingPlanSyncSchema } from './matching_plan_sync_schemas';
import { HolidayCaseRepricingSchema } from '../scheduling/holiday_schemas';

const ISO_DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/;
const HEX_SHA256_PATTERN = /^[0-9a-f]{64}$/;

function isCanonicalIsoDate(value: string): boolean {
  if (!ISO_DATE_PATTERN.test(value)) return false;
  const [year, month, day] = value.split('-').map(Number);
  const candidate = new Date(Date.UTC(year, month - 1, day));
  return (
    candidate.getUTCFullYear() === year &&
    candidate.getUTCMonth() === month - 1 &&
    candidate.getUTCDate() === day
  );
}

export const IsoDateSchema = z.string().refine(isCanonicalIsoDate, {
  message: '預期有效的 ISO 日期 YYYY-MM-DD',
});

export const FingerprintSchema = z.string().regex(HEX_SHA256_PATTERN, {
  message: '預期 64 位元小寫 Hex SHA-256 指紋',
});

export const ReasonSchema = z
  .string()
  .refine(
    (val) => {
      const trimmed = val.trim();
      return trimmed.length <= 500 && val.length <= 500;
    },
    {
      message: '原因最多 500 字元',
    }
  );

export function createOrderMutationEnvelopeSchema<T>(dataSchema: z.ZodType<T>) {
  return z
    .object({
      success: z.boolean(),
      message: z.string(),
      data: dataSchema.nullable(),
      error: z.string().nullable(),
    })
    .strict();
}

// ============================================================================
// 1. Confirmed Service Dates Schemas (api/schemas/service_date_confirmation.py)
// ============================================================================

export const ServiceWeekSchema = z
  .object({
    week_number: z.number().int().gt(0),
    period_start: IsoDateSchema,
    period_end: IsoDateSchema,
    service_dates: z.array(IsoDateSchema),
    service_day_count: z.number().int().gt(0),
  })
  .strict();

export type ServiceWeek = z.infer<typeof ServiceWeekSchema>;

export const BoundServiceStaffSchema = z
  .object({
    staff_id: z.number().int().gt(0),
    staff_name: z.string().min(1),
  })
  .strict();

const AdjustableServiceDaySchema = z.object({
  service_date: IsoDateSchema,
  staff_id: z.number().int().positive().nullable(),
  hours_override: z.union([z.literal(4), z.literal(8)]).nullable(),
  service_hours: z.number(),
}).strict();

const ServiceDateAdjustmentQuerySchema = z.object({
  accounting_result: HolidayCaseRepricingSchema.nullable().optional(),
  days: z.array(AdjustableServiceDaySchema),
  staff: z.array(BoundServiceStaffSchema),
  pairs: z.array(z.object({
    receipt_id: z.number().int().positive(),
    removed: z.array(AdjustableServiceDaySchema),
    inserted: z.array(AdjustableServiceDaySchema),
  }).strict()),
  total_hours: z.number(),
  contracted_daily_hours: z.number(),
  nominal_daily_hours: z.array(z.number().positive()).optional(),
  first_schedule_days: z.array(AdjustableServiceDaySchema),
}).strict();

export type ServiceDateAdjustmentQuery = z.infer<typeof ServiceDateAdjustmentQuerySchema>;
export const ServiceDateAdjustmentPreviewSchema = z.object({
  order_version: z.number().int().nonnegative(),
  scheduling_version: z.number().int().nonnegative(),
  confirmed_version: z.number().int().positive().nullable(),
  preview_fingerprint: FingerprintSchema,
  removed: z.array(AdjustableServiceDaySchema),
  inserted: z.array(AdjustableServiceDaySchema),
}).strict();

export const ServiceDateAdjustmentReceiptSchema = z.object({
  case_result: HolidayCaseRepricingSchema.nullable().optional(),
  receipt_id: z.number().int().positive(),
  scheduling_version: z.number().int().nonnegative(),
  confirmed_version: z.number().int().positive().nullable(),
}).strict();

const ServiceDateAdjustmentHistoryDaySchema = z.strictObject({
  service_date: IsoDateSchema,
  staff_id: z.number().int().positive().nullable(),
  hours_override: z.union([z.literal(4), z.literal(8)]).nullable(),
  service_hours: z.union([z.literal(4), z.literal(8)]).nullable(),
});
export const ServiceDateAdjustmentHistoryViewSchema = z.strictObject({
  service_date_adjustment_history: z.array(z.strictObject({
    receipt_id: z.number().int().positive(),
    operation: z.enum(['merge', 'split', 'reverse']),
    created_at: z.string().datetime({ offset: true }),
    actor: z.string(),
    source: z.array(ServiceDateAdjustmentHistoryDaySchema),
    target: z.array(ServiceDateAdjustmentHistoryDaySchema),
    reverse_receipt_id: z.number().int().positive().nullable(),
  })),
});
export type ServiceDateAdjustmentHistoryView = z.infer<typeof ServiceDateAdjustmentHistoryViewSchema>;

export const ServiceDateAdjustmentPayloadSchema = z.object({
  source_dates: z.array(IsoDateSchema).min(1).max(2),
  targets: z.array(z.object({ service_date: IsoDateSchema, staff_id: z.number().int().positive() })).max(2),
  reverse_receipt_id: z.number().int().positive().nullable(),
  initial_dates: z.array(IsoDateSchema).optional(),
}).strict();

export type ServiceDateAdjustmentPayload = z.infer<typeof ServiceDateAdjustmentPayloadSchema>;
export type ServiceDateAdjustmentPreview = z.infer<typeof ServiceDateAdjustmentPreviewSchema>;

export const ServiceDateConfirmationQueryViewSchema = z
  .object({
    case_no: z.string().min(1),
    order_version: z.number().int().min(0),
    scheduling_version: z.number().int().min(0),
    contracted_service_days: z.number().int().gt(0),
    suggested_dates: z.array(IsoDateSchema),
    selectable_dates: z.array(IsoDateSchema),
    current_version: z.number().int().min(1).nullable(),
    current_dates: z.array(IsoDateSchema),
    effective_service_dates: z.array(IsoDateSchema).optional(),
    bound_staff: z.array(BoundServiceStaffSchema),
    arrangement_pending: z.boolean(),
    historical_schedule_pending: z.boolean().optional(),
    date_adjustment: ServiceDateAdjustmentQuerySchema.nullish(),
  })
  .strict();

export type ServiceDateConfirmationQueryView = z.infer<
  typeof ServiceDateConfirmationQueryViewSchema
>;

export const HistoricalArrangementSegmentPayloadSchema = z.object({
  staff_id: z.number().int().gt(0),
  service_dates: z.array(IsoDateSchema).min(1),
}).strict();

export const HistoricalArrangementPreviewPayloadSchema = z.object({
  segments: z.array(HistoricalArrangementSegmentPayloadSchema).min(1).max(4),
}).strict();

export const HistoricalArrangementApplyPayloadSchema = HistoricalArrangementPreviewPayloadSchema.extend({
  expected_order_version: z.number().int().min(0),
  expected_scheduling_version: z.number().int().min(0),
  expected_confirmed_version: z.number().int().gt(0),
  preview_fingerprint: FingerprintSchema,
  reason: ReasonSchema,
}).strict();

export const HistoricalScheduleSavePayloadSchema = HistoricalArrangementPreviewPayloadSchema.extend({
  actual_start_date: IsoDateSchema,
  expected_order_version: z.number().int().min(0),
  expected_scheduling_version: z.number().int().min(0),
  expected_confirmed_version: z.number().int().gt(0).nullable(),
  reason: ReasonSchema,
}).strict();

export type HistoricalScheduleSavePayload = z.input<typeof HistoricalScheduleSavePayloadSchema>;

export const HistoricalArrangementPreviewViewSchema = z.object({
  case_no: z.string().min(1),
  order_version: z.number().int().min(0),
  scheduling_version: z.number().int().min(0),
  confirmed_version: z.number().int().gt(0),
  segments: z.array(z.object({
    staff_id: z.number().int().gt(0),
    assigned_start_date: IsoDateSchema,
    assigned_end_date: IsoDateSchema,
    service_dates: z.array(IsoDateSchema).min(1),
  }).strict()).min(1),
  preview_fingerprint: FingerprintSchema,
}).strict();

export const HistoricalArrangementReceiptViewSchema = z.object({
  case_no: z.string().min(1),
  scheduling_version: z.number().int().min(0),
  generation_number: z.number().int().gt(0),
  assignment_ids: z.array(z.number().int().gt(0)).min(1),
  preview_fingerprint: FingerprintSchema,
}).strict();

export type HistoricalArrangementSegmentPayload = z.infer<typeof HistoricalArrangementSegmentPayloadSchema>;
export type HistoricalArrangementPreviewView = z.infer<typeof HistoricalArrangementPreviewViewSchema>;
export type HistoricalArrangementReceiptView = z.infer<typeof HistoricalArrangementReceiptViewSchema>;

export const ServiceDateConfirmationPreviewViewSchema = z
  .object({
    case_no: z.string().min(1),
    order_version: z.number().int().min(0),
    scheduling_version: z.number().int().min(0),
    current_version: z.number().int().min(1).nullable(),
    service_dates: z.array(IsoDateSchema),
    weeks: z.array(ServiceWeekSchema),
    preview_fingerprint: FingerprintSchema,
  })
  .strict();

export type ServiceDateConfirmationPreviewView = z.infer<
  typeof ServiceDateConfirmationPreviewViewSchema
>;

export const ServiceDateConfirmationReceiptViewSchema = z
  .object({
    case_no: z.string().min(1),
    confirmed_version: z.number().int().gt(0),
    order_version: z.number().int().min(0),
    scheduling_version: z.number().int().min(0),
    service_dates: z.array(IsoDateSchema),
    preview_fingerprint: FingerprintSchema,
    matching_plan_sync: MatchingPlanSyncSchema.nullish(),
    accounting_freeze_reminder: z.string().nullish(),
    accounting_due_date_account_version: z.number().int().min(0).nullish(),
  })
  .strict();

export type ServiceDateConfirmationReceiptView = z.infer<
  typeof ServiceDateConfirmationReceiptViewSchema
>;

export const ServiceDatePreviewPayloadSchema = z
  .object({
    service_dates: z.array(IsoDateSchema).min(1),
  })
  .strict();

export type ServiceDatePreviewPayload = z.infer<
  typeof ServiceDatePreviewPayloadSchema
>;

export const ServiceDateApplyPayloadSchema = z
  .object({
    service_dates: z.array(IsoDateSchema).min(1),
    expected_order_version: z.number().int().min(0),
    expected_scheduling_version: z.number().int().min(0),
    preview_fingerprint: FingerprintSchema,
    reason: ReasonSchema,
  })
  .strict();

export type ServiceDateApplyPayload = z.infer<
  typeof ServiceDateApplyPayloadSchema
>;

// ============================================================================
// 2. Controlled Order Reopen Schemas (api/schemas/order_reopen.py)
// ============================================================================

export const OrderReopenPreviewViewSchema = z
  .object({
    case_no: z.string().min(1),
    order_version: z.number().int().min(0),
    client_finance_version: z.number().int().min(0).nullable(),
    payroll_version: z.number().int().min(0).nullable(),
    cancellation_event_id: z.number().int().gt(0),
    before_status: z.literal('訂單取消'),
    after_status: z.enum(['洽談中', '訂單成立', '服務中']),
    requires_fresh_scheduling_preview: z.literal(true),
    restored_assignment_ids: z.array(z.number().int()).length(0),
    restored_schedule_ids: z.array(z.number().int()).length(0),
    restored_lock_ids: z.array(z.number().int()).length(0),
    preview_fingerprint: FingerprintSchema,
  })
  .strict();

export type OrderReopenPreviewView = z.infer<
  typeof OrderReopenPreviewViewSchema
>;

export const OrderReopenReceiptViewSchema = z
  .object({
    case_no: z.string().min(1),
    order_version: z.number().int().min(0),
    lifecycle_status: z.enum(['洽談中', '訂單成立', '服務中']),
    cancellation_event_id: z.number().int().gt(0),
    requires_fresh_scheduling_preview: z.literal(true),
    preview_fingerprint: FingerprintSchema,
  })
  .strict();

export type OrderReopenReceiptView = z.infer<
  typeof OrderReopenReceiptViewSchema
>;

export const OrderReopenApplyPayloadSchema = z
  .object({
    expected_order_version: z.number().int().min(0),
    expected_client_finance_version: z.number().int().min(0).nullable(),
    expected_payroll_version: z.number().int().min(0).nullable(),
    preview_fingerprint: FingerprintSchema,
    reason: ReasonSchema,
  })
  .strict();

export type OrderReopenApplyPayload = z.infer<
  typeof OrderReopenApplyPayloadSchema
>;
