/**
 * File: order_query_schemas.ts
 * Description: 嚴格解碼八個核准的 Orders 唯讀查詢回應。
 */
import { z } from 'zod';
import { MatchingPlanSyncSchema } from './matching_plan_sync_schemas';
import { OrderedPricingChoiceSchema, OrderedPricingOptionSchema, ServiceDayQuotaSchema } from './ordered_pricing_schemas';

const DateOnlySchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
const TimeOnlySchema = z.string().regex(/^\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$/);
const Sha256Schema = z.string().regex(/^[0-9a-f]{64}$/);

export const OrderSummaryItemSchema = z.strictObject({
  case_no: z.string().min(1),
  client_name: z.string(),
  order_status: z.string(),
  staff_name: z.string().nullable(),
  staff_display_label: z.string().nullable().optional(),
  scheduled_staff_display_label: z.string().nullable().optional(),
  recommended_staff_display_label: z.string().nullable().optional(),
  identity_status: z.string().nullable(),
  start_date: DateOnlySchema.nullable(),
  end_date: DateOnlySchema.nullable(),
  actual_start_date: DateOnlySchema.nullable(),
  actual_end_date: DateOnlySchema.nullable(),
  historical_source_start_date: DateOnlySchema.nullable().optional(),
  historical_source_end_date: DateOnlySchema.nullable().optional(),
  service_days: z.number().int().positive().nullable(),
  total_employer_self_pay_payable: z.number().int().nonnegative().nullable(),
});
export type OrderSummaryItem = z.infer<typeof OrderSummaryItemSchema>;

export const OrderSummaryPageSchema = z.strictObject({
  items: z.array(OrderSummaryItemSchema),
  next_cursor: z.string().nullable(),
  etag: Sha256Schema,
});
type DecodedOrderSummaryPage = z.infer<typeof OrderSummaryPageSchema>;
export type OrderSummaryPage = DecodedOrderSummaryPage & {
  /** Compatibility-only read used by the not-yet-migrated OrderTracker. */
  readonly total_count?: never;
};

export const OrderDetailSchema = z.strictObject({
  staff_display_label: z.string().nullish(),
  case_no: z.string().min(1),
  client_id: z.number().int().positive(),
  staff_id: z.number().int().positive().nullable(),
  client_name: z.string(),
  staff_name: z.string().nullable(),
  order_status: z.string(),
  identity_status: z.string().nullable(),
  cancel_reason: z.string().nullable(),
  line_group_id: z.string().nullable(),
  contract_identity: z.string().nullable(),
  actual_start_date: DateOnlySchema.nullable(),
  actual_end_date: DateOnlySchema.nullable(),
  deposit_date: DateOnlySchema.nullable(),
  start_date: DateOnlySchema.nullable(),
  end_date: DateOnlySchema.nullable(),
  service_days: z.number().int().nonnegative(),
  service_hours_per_day: z.number().nonnegative().multipleOf(0.5),
  deposit_service_days: z.number().int().nonnegative().nullable(),
  floor_fee: z.number().int().nonnegative(),
  custom_rest_dates: z.string().nullable(),
  service_day_quotas: z.array(ServiceDayQuotaSchema).min(1).optional(),
});
export type OrderDetail = z.infer<typeof OrderDetailSchema>;

export const OrderServiceModeSchema = z.enum(['休周六', '休周日', '週休2日', '連續服務']);

export const OrderCalendarDetailSchema = z.strictObject({
  case_no: z.string().min(1),
  service_mode: OrderServiceModeSchema.nullable(),
  original_service_type: z.string().nullable().optional(),
});
export type OrderCalendarDetail = z.infer<typeof OrderCalendarDetailSchema>;

export const ServiceTimeTermsSchema = z.strictObject({
  start_time: TimeOnlySchema.nullable(),
  end_time: TimeOnlySchema.nullable(),
  end_day_offset: z.number().int().min(0).max(1).nullable(),
});
export type ServiceTimeTerms = z.infer<typeof ServiceTimeTermsSchema>;

export const OrderTermsDetailSchema = z.strictObject({
  planned_start_date: DateOnlySchema,
  service_days: z.number().int().positive(),
  service_hours_per_day: z.number().positive().max(24).multipleOf(0.5),
  requires_cooking: z.boolean().nullable(),
  floor_fee_ntd: z.number().int().nonnegative(),
  service_time: ServiceTimeTermsSchema,
  service_day_quotas: z.array(ServiceDayQuotaSchema).optional(),
  ordered_pricing_choices: z.array(OrderedPricingChoiceSchema).optional(),
});
export type OrderTermsDetail = z.infer<typeof OrderTermsDetailSchema>;

export const AdjustedServiceSourceDaySchema = z.strictObject({
  source_date: DateOnlySchema,
  source_day_hours: z.number().positive().max(24).multipleOf(0.5),
  physical_days: z.array(z.strictObject({
    service_date: DateOnlySchema, assignment_id: z.number().int().positive(), staff_id: z.number().int().positive(),
    hours: z.number().positive().max(24).multipleOf(0.5),
  })).min(1),
});

export const OrderTermsSchema = z.strictObject({
  case_no: z.string().min(1),
  order_version: z.number().int().nonnegative(),
  scheduling_version: z.number().int().nonnegative(),
  scheduling_generation: z.number().int().nonnegative(),
  client_finance_version: z.number().int().nonnegative().nullable(),
  payroll_version: z.number().int().nonnegative().nullable(),
  service_data_locked: z.boolean(),
  service_quantity_lock_reason: z.enum(['service_started', 'service_started_replacement_blocked']).nullish(),
  actual_start_date: DateOnlySchema.nullish(),
  service_mode: OrderServiceModeSchema.nullish(),
  floor_fee_correction_available: z.boolean().optional(),
  historical_terms_correction_available: z.boolean().optional(),
  historical_accounting_pending: z.array(z.string().min(1)).optional(),
  terms: OrderTermsDetailSchema,
  ordered_pricing_options: z.array(OrderedPricingOptionSchema).optional(),
  matching_plan_sync: MatchingPlanSyncSchema.nullish(),
  adjusted_service_source_days: z.array(AdjustedServiceSourceDaySchema).nullish(),
  adjusted_service_source_days_required: z.boolean().optional(),
  confirmed_service_dates: z.array(DateOnlySchema).optional(),
  confirmed_service_date_version: z.number().int().nonnegative().nullable().optional(),
  assignments: z.array(z.strictObject({
    assignment_id: z.number().int().positive(), staff_id: z.number().int().positive(),
    service_days: z.number().int().positive(), service_dates: z.array(DateOnlySchema).optional(),
  })).optional(),
});
export type OrderTerms = z.infer<typeof OrderTermsSchema>;

export const FormManagementContextSchema = z.strictObject({
  case_no: z.string().min(1),
  service_time: z.string().nullable(),
  service_type: z.string().nullable(),
  delivery_type: z.string().nullable(),
  residence_type: z.string().nullable(),
  city: z.string().nullable(),
  identity_status: z.string().nullable(),
});
export type FormManagementContext = z.infer<typeof FormManagementContextSchema>;

export const ActualStartSchema = z.strictObject({
  case_no: z.string().min(1),
  current_actual_start_date: DateOnlySchema.nullable(),
  planned_start_date: DateOnlySchema,
  service_data_locked: z.boolean(),
  order_version: z.number().int().nonnegative(),
  scheduling_version: z.number().int().nonnegative().nullable(),
  scheduling_generation: z.number().int().nonnegative().nullable(),
  client_finance_version: z.number().int().nonnegative().nullable(),
  payroll_version: z.number().int().nonnegative().nullable(),
  has_formal_assignments: z.boolean(),
});
export type ActualStart = z.infer<typeof ActualStartSchema>;

export const ContractCompletionSchema = z.strictObject({
  case_no: z.string().min(1),
  order_version: z.number().int().nonnegative(),
  client_finance_version: z.number().int().nonnegative(),
  contract_identity: z.string().nullable(),
  contract_completed: z.boolean(),
  lifecycle_status: z.string(),
  deposit_settled: z.boolean(),
  service_time_terms_complete: z.boolean(),
  completion_available: z.boolean(),
  domain_blockers: z.array(z.string()),
});
export type ContractCompletion = z.infer<typeof ContractCompletionSchema>;

export const AssignmentSegmentSchema = z.strictObject({
  assignment_id: z.number().int().positive().nullable(),
  candidate_key: z.string().nullable(),
  staff_id: z.number().int().positive(),
  sequence: z.number().int().positive(),
  assigned_start_date: DateOnlySchema,
  assigned_end_date: DateOnlySchema,
  official_service_dates: z.array(DateOnlySchema),
  actual_hours: z.number().nonnegative().multipleOf(0.5).nullable(),
  lineage_source_assignment_ids: z.array(z.number().int()),
});
export type AssignmentSegment = z.infer<typeof AssignmentSegmentSchema>;

export const AssignmentPlanSchema = z.strictObject({
  case_no: z.string().min(1),
  order_version: z.number().int().nonnegative(),
  scheduling_version: z.number().int().nonnegative(),
  scheduling_generation: z.number().int().nonnegative(),
  client_finance_version: z.number().int().nonnegative().nullable(),
  payroll_version: z.number().int().nonnegative().nullable(),
  contracted_service_days: z.number().int().positive(),
  service_hours_per_day: z.number().positive().max(24).multipleOf(0.5).nullable(),
  service_started: z.boolean(),
  assignments: z.array(AssignmentSegmentSchema),
});
export type AssignmentPlan = z.infer<typeof AssignmentPlanSchema>;

/** Compatibility-only denied payloads for OrderTracker; no decoder or client method exists. */

export function createOrderQueryEnvelopeSchema<T>(dataSchema: z.ZodType<T>) {
  return z.strictObject({
    success: z.boolean(),
    message: z.string(),
    data: dataSchema,
    error: z.string().nullable(),
  });
}
