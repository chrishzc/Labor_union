/**
 * File: order_cancellation_client.ts
 * Description: 提供 Orders Cancellation 嚴格 typed Query／Preview／Apply client。
 */
import { z } from 'zod';
import { notifyCaseAccountingChanged } from '../shared/case_accounting_changes';
import { exactNtd } from '../shared/exact_ntd';
import { sessionClient } from '../auth/session_client';
import { decodePayload } from '../shared/runtime_decoder';
import { transport, type RequestOptions } from '../shared/transport';
import { ApiHttpError } from '../shared/typed_errors';
import { OrderLifecycleStatusSchema } from './order_stage_projection_schemas';

const DateOnlySchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
export const ServiceDaySchema = z.strictObject({
  service_date: DateOnlySchema,
  staff_id: z.number().int().positive(),
  reason: z.string().max(500).nullable(),
});
const MoneySchema = z.strictObject({ amount: z.number().int().nonnegative() });
const ClientMoneySchema = z.strictObject({ amount: exactNtd.refine(value => value >= 0) });
const SchedulingAssignmentSchema = z.strictObject({
  candidate_key: z.string().min(1),
  source_assignment_id: z.number().int().positive().nullable(),
  staff_id: z.number().int().positive(),
  sequence: z.number().int().positive(),
  assigned_start_date: DateOnlySchema,
  assigned_end_date: DateOnlySchema,
  service_dates: z.array(DateOnlySchema),
  actual_hours: z.number().nonnegative().multipleOf(0.5),
  lineage_source_assignment_ids: z.array(z.number().int().positive()),
  double_pay_dates: z.array(DateOnlySchema),
  service_hours_overrides: z.array(z.tuple([DateOnlySchema, z.union([z.literal(4), z.literal(8)])])).optional(),
});
const SchedulingBufferSchema = z.strictObject({
  candidate_key: z.string().min(1),
  staff_id: z.number().int().positive(),
  dates: z.array(DateOnlySchema),
  active: z.boolean(),
});
const SchedulingImpactSchema = z.strictObject({
  case_no: z.string().min(1),
  generation_number: z.number().int().nonnegative(),
  expected_aggregate_version: z.number().int().nonnegative(),
  resulting_aggregate_version: z.number().int().nonnegative(),
  cancelled_assignment_ids: z.array(z.number().int().positive()),
  assignments: z.array(SchedulingAssignmentSchema),
  buffers: z.array(SchedulingBufferSchema),
});
const ClientStagePlanSchema = z.strictObject({
  payment_stage: z.string().min(1),
  service_dates: z.array(DateOnlySchema),
  amount: ClientMoneySchema,
  due_date: DateOnlySchema.nullable(),
});
export const ClientFinanceDirectionSchema = z.enum([
  'refund_due',
  'additional_charge_due',
  'no_finance_change',
]);
const ClientObligationActionSchema = z.strictObject({
  action: z.string().min(1),
  payment_stage: z.string().min(1),
  obligation_identity: z.string().min(1),
  before_amount: ClientMoneySchema,
  after_amount: ClientMoneySchema,
  obligation_amount: ClientMoneySchema,
  before_due_date: DateOnlySchema.nullable(),
  after_due_date: DateOnlySchema.nullable(),
  source_obligation_identity: z.string().min(1).nullable(),
  direction: ClientFinanceDirectionSchema,
  direction_amount_ntd: exactNtd.refine(value => value >= 0),
}).superRefine((value, context) => {
  if (value.direction === 'no_finance_change' && value.direction_amount_ntd !== 0) {
    context.addIssue({
      code: z.ZodIssueCode.custom,
      path: ['direction_amount_ntd'],
      message: 'no_finance_change direction amount must be zero',
    });
  } else if (value.direction !== 'no_finance_change' && value.direction_amount_ntd <= 0) {
    context.addIssue({
      code: z.ZodIssueCode.custom,
      path: ['direction_amount_ntd'],
      message: 'financial direction amount must be positive',
    });
  }
});
const ClientSettlementSchema = z.strictObject({
  deposit_settled: z.boolean(),
  all_formal_obligations_settled: z.boolean(),
  fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
});
const ClientFinanceImpactSchema = z.strictObject({
  case_no: z.string().min(1),
  expected_account_version: z.number().int().nonnegative(),
  resulting_account_version: z.number().int().nonnegative(),
  stage_plans: z.array(ClientStagePlanSchema),
  actions: z.array(ClientObligationActionSchema),
  settlement: ClientSettlementSchema,
  blockers: z.array(z.string()),
  fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
  cancellation_settlement: z.strictObject({
    service_due_ntd: exactNtd.refine(value => value >= 0),
    fee_ntd: exactNtd.refine(value => value >= 0),
    net_received_ntd: exactNtd,
    refund_due_ntd: exactNtd.refine(value => value >= 0),
    additional_charge_due_ntd: exactNtd.refine(value => value >= 0),
    fee_received_ntd: exactNtd.refine(value => value >= 0),
    fee_reason: z.string(),
    processed_on: DateOnlySchema.nullable(),
  }).nullable().optional(),
});
const PayrollAssignmentSchema = z.strictObject({
  assignment_identity: z.string().min(1),
  staff_id: z.number().int().positive(),
  official_service_day_count: z.number().int().nonnegative(),
  actual_hours: z.number().nonnegative().multipleOf(0.5),
  double_pay_hours: z.number().int().nonnegative(),
  hourly_rate: MoneySchema,
  service_salary: MoneySchema,
  floor_fee_allocated: MoneySchema,
  effective_adjustments: MoneySchema,
  total_payable: MoneySchema,
  covered_salary: z.number().int().nonnegative(),
  excess_salary: z.number().int().nonnegative(),
  directly_subsidized: z.boolean(),
  tiered_pricing: z.boolean(),
});
const PayrollCandidateSchema = z.strictObject({
  assignments: z.array(PayrollAssignmentSchema),
  earned_floor_fee: MoneySchema,
  total_payable: MoneySchema,
  fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
});
const PayrollRateSnapshotSchema = z.strictObject({
  assignment_identity: z.string().min(1),
  policy_version: z.string().min(1),
  policy_kind: z.string().min(1),
  hourly_rate: MoneySchema,
  tiered: z.strictObject({
    covered_rate: z.number().int().nonnegative(),
    excess_rate: z.number().int().positive(),
    subsidy_hours: z.number().nonnegative(),
    directly_subsidized: z.boolean(),
  }).nullable(),
});
const PayrollActionSchema = z.strictObject({
  action: z.string().min(1),
  obligation_identity: z.string().min(1),
  source_obligation_identity: z.string().min(1).nullable(),
  source_assignment_id: z.number().int().positive().nullable(),
  candidate_assignment_key: z.string().min(1).nullable(),
  staff_id: z.number().int().positive(),
  obligation_kind: z.string().min(1),
  direction: z.string().min(1),
  amount: MoneySchema,
  due_date: DateOnlySchema.nullable(),
});
const PayrollSpecialPayEventSchema = z.strictObject({
  assignment_identity: z.string().min(1),
  assignment_sequence: z.number().int().positive(),
  service_dates: z.array(DateOnlySchema),
});
const PayrollImpactSchema = z.strictObject({
  case_no: z.string().min(1),
  expected_payroll_version: z.number().int().nonnegative(),
  resulting_payroll_version: z.number().int().nonnegative(),
  payroll: PayrollCandidateSchema,
  carried_rate_snapshots: z.array(PayrollRateSnapshotSchema),
  actions: z.array(PayrollActionSchema),
  special_pay_events: z.array(PayrollSpecialPayEventSchema),
  blockers: z.array(z.string()),
  fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
});
const LifecycleImpactSchema = z.strictObject({
  case_no: z.string().min(1),
  before_status: OrderLifecycleStatusSchema,
  after_status: z.enum(['訂單取消', '成立後未服務']),
  actual_end_date: DateOnlySchema.nullable(),
  cancellation_effective: z.boolean(),
  fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
  establishment_evidence: z.strictObject({
    lifecycle_event_ids: z.array(z.number().int().positive()),
    historical_adoption_ids: z.array(z.number().int().positive()),
    current_owner_status: OrderLifecycleStatusSchema.nullable(),
  }).optional(),
});
const CaregiverOptionSchema = z.strictObject({
  staff_id: z.number().int().positive(),
  display_name: z.string().min(1),
});
const HistoricalUnservedCorrectionSchema = z.strictObject({
  reason: z.string().trim().max(500),
  evidence_source: z.string().trim().max(191),
  confirmed_actual_service_day_count: z.literal(0),
});
const EvidenceIds = z.array(z.number().int().positive());
const HistoricalUnservedCorrectionQuerySchema = z.strictObject({
  blockers: z.array(z.string()),
  review_codes: z.array(z.string()).optional(),
  establishment_lifecycle_event_ids: EvidenceIds,
  establishment_adoption_receipt_ids: EvidenceIds,
  establishment_owner_status: OrderLifecycleStatusSchema.nullable(),
  historical_adoption_receipt_ids: EvidenceIds,
  historical_absence_event_ids: EvidenceIds,
  adopted_assignment_ids: EvidenceIds.optional(),
  actual_service_evidence: z.array(z.string()),
  actual_start_date: DateOnlySchema.nullable(),
  actual_end_date: DateOnlySchema.nullable(),
  prior_fee_ntd: exactNtd,
  prior_fee_reason: z.string(),
  net_cash_received_ntd: exactNtd.nullable(),
  prior_cancellation_event_id: z.number().int().positive().nullable(),
  client_obligations: z.array(z.strictObject({
    obligation_identity: z.string().min(1),
    payment_stage: z.string().min(1),
    contracted_ntd: exactNtd,
    settled_ntd: exactNtd,
  })),
  payroll_obligations: z.array(z.strictObject({
    obligation_identity: z.string().min(1),
    obligation_kind: z.string().min(1),
    staff_id: z.number().int().positive(),
    contracted_ntd: exactNtd,
    outstanding_ntd: exactNtd,
    paid_ntd: exactNtd,
  })),
});

export const OrderCancellationQuerySchema = z.strictObject({
  case_no: z.string().min(1),
  lifecycle_status: OrderLifecycleStatusSchema,
  actual_start_date: DateOnlySchema.nullable(),
  contracted_service_days: z.number().int().positive(),
  service_hours_per_day: z.number().positive().max(24).multipleOf(0.5),
  service_started: z.boolean(),
  historical_mid_service_confirmation_available: z.boolean(),
  service_data_locked: z.boolean(),
  order_version: z.number().int().nonnegative(),
  scheduling_version: z.number().int().nonnegative().nullable(),
  scheduling_generation: z.number().int().nonnegative().nullable(),
  client_finance_version: z.number().int().nonnegative().nullable(),
  payroll_version: z.number().int().nonnegative().nullable(),
  confirmed_service_days: z.array(ServiceDaySchema),
  caregiver_options: z.array(CaregiverOptionSchema),
  historical_unserved_correction: HistoricalUnservedCorrectionQuerySchema.nullable().optional(),
});

export const OrderCancellationPreviewSchema = z.strictObject({
  cancellation_date: DateOnlySchema,
  actual_start_date: DateOnlySchema.nullable(),
  actual_end_date: DateOnlySchema.nullable(),
  confirmed_service_days: z.array(ServiceDaySchema),
  official_service_day_count: z.number().int().nonnegative(),
  official_service_hours: z.number().nonnegative().multipleOf(0.5),
  order_version: z.number().int().nonnegative(),
  scheduling_version: z.number().int().nonnegative().nullable(),
  scheduling_generation: z.number().int().nonnegative().nullable(),
  client_finance_version: z.number().int().nonnegative().nullable(),
  payroll_version: z.number().int().nonnegative().nullable(),
  scheduling: SchedulingImpactSchema.nullable(),
  client_finance_impact: ClientFinanceImpactSchema.nullable(),
  payroll_impact: PayrollImpactSchema.nullable(),
  lifecycle_impact: LifecycleImpactSchema,
  historical_unserved_correction: z.strictObject({
    classification_only: z.boolean(),
    client_cash_difference_requires_review: z.boolean().optional(),
    retired_adopted_assignment_ids: EvidenceIds,
    payroll_recoveries: z.array(z.strictObject({
      obligation_identity: z.string().min(1),
      staff_id: z.number().int().positive(),
      paid_ntd: exactNtd,
      recovery_increase_ntd: exactNtd,
    })),
  }).nullable().optional(),
  preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
});

export const OrderCancellationReceiptSchema = z.strictObject({
  case_no: z.string().min(1),
  order_version: z.number().int().nonnegative(),
  scheduling_version: z.number().int().nonnegative().nullable(),
  scheduling_generation: z.number().int().nonnegative().nullable(),
  client_finance_version: z.number().int().nonnegative().nullable(),
  payroll_version: z.number().int().nonnegative().nullable(),
  lifecycle_status: z.enum(['訂單取消', '成立後未服務']),
  actual_end_date: DateOnlySchema.nullable(),
  official_service_day_count: z.number().int().nonnegative(),
  official_service_hours: z.number().nonnegative().multipleOf(0.5),
  cancelled_assignment_ids: z.array(z.number().int().positive()),
  created_assignment_keys: z.array(z.string().min(1)),
  preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
});

export const OrderCancellationApplyPayloadSchema = z.strictObject({
  confirmed_service_days: z.array(ServiceDaySchema),
  expected_order_version: z.number().int().nonnegative(),
  expected_scheduling_version: z.number().int().nonnegative().nullable(),
  expected_client_finance_version: z.number().int().nonnegative().nullable(),
  expected_payroll_version: z.number().int().nonnegative().nullable(),
  preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
  reason: z.string().trim().max(500),
  fee_ntd: z.string().regex(/^[0-9]+$/).optional(),
  fee_reason: z.string().trim().max(500).optional(),
  historical_unserved_correction: HistoricalUnservedCorrectionSchema.optional(),
});

const envelope = <T>(schema: z.ZodType<T>) => z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: schema,
  error: z.string().nullable(),
});

export type OrderCancellationQuery = z.infer<typeof OrderCancellationQuerySchema>;
export type OrderCancellationPreview = z.infer<typeof OrderCancellationPreviewSchema>;
export type OrderCancellationReceipt = z.infer<typeof OrderCancellationReceiptSchema>;
export type OrderCancellationApplyPayload = z.infer<typeof OrderCancellationApplyPayloadSchema>;
export type ServiceDay = z.infer<typeof ServiceDaySchema>;
export type HistoricalUnservedCorrection = z.infer<typeof HistoricalUnservedCorrectionSchema>;
type CancellationPreviewOptions = { fee_ntd: string; fee_reason: string }
  | { historical_unserved_correction: HistoricalUnservedCorrection };

interface ApplyOptions {
  idempotencyKey: string;
  /** The initial authenticated actor is frozen for a recovery POST. */
  actor?: string;
  signal?: AbortSignal;
}

function options(signal?: AbortSignal, headers?: Record<string, string>): RequestOptions {
  return { signal, token: sessionClient.getToken(), headers };
}

function decode<T>(schema: z.ZodType<T>, raw: unknown): T {
  const result = decodePayload(envelope<T>(schema), raw);
  if (!result.success) throw new ApiHttpError(400, 'ORDER_CANCELLATION_FAILED', result.error ?? result.message, false, raw);
  return result.data;
}

function adaptCancellationQueryForWorkbench(result: OrderCancellationQuery): OrderCancellationQuery {
  if (result.service_started || !result.historical_mid_service_confirmation_available) return result;
  // This is a React workbench capability adapter only. The server root remains
  // service_started=false until canonical cancellation confirms actual service facts.
  return { ...result, service_started: true };
}

export const orderCancellationClient = {
  async query(caseNo: string, signal?: AbortSignal): Promise<OrderCancellationQuery> {
    const raw = await transport.get(`/api/v1/orders/${encodeURIComponent(caseNo)}/cancellation`, options(signal));
    const result = decode(OrderCancellationQuerySchema, raw);
    if (result.case_no !== caseNo) throw new Error('訂單取消案件識別不一致。');
    return adaptCancellationQueryForWorkbench(result);
  },
  async preview(caseNo: string, confirmedServiceDays: ServiceDay[], signal?: AbortSignal, change?: CancellationPreviewOptions): Promise<OrderCancellationPreview> {
    const raw = await transport.post(
      `/api/v1/orders/${encodeURIComponent(caseNo)}/cancellation/preview`,
      { confirmed_service_days: confirmedServiceDays, ...change },
      options(signal, { 'X-Correlation-ID': `orders-cancellation-preview-${caseNo}-${Date.now()}` }),
    );
    return decode(OrderCancellationPreviewSchema, raw);
  },
  async receipt(caseNo: string, idempotencyKey: string, signal?: AbortSignal): Promise<OrderCancellationReceipt> {
    const key = idempotencyKey.trim();
    if (!key || key.length > 191) {
      throw new Error('Idempotency-Key 必須為 1 至 191 字元。');
    }
    const raw = await transport.get(
      `/api/v1/orders/${encodeURIComponent(caseNo)}/cancellation/receipt`,
      options(signal, { 'Idempotency-Key': key }),
    );
    const result = decode(OrderCancellationReceiptSchema, raw);
    if (result.case_no !== caseNo) throw new Error('訂單取消收據案件識別不一致。');
    notifyCaseAccountingChanged(caseNo);
    return result;
  },
  async apply(
    caseNo: string,
    payload: OrderCancellationApplyPayload,
    source: ApplyOptions,
  ): Promise<OrderCancellationReceipt> {
    const idempotencyKey = source.idempotencyKey.trim();
    if (!idempotencyKey || idempotencyKey.length > 191) {
      throw new Error('Idempotency-Key 必須為 1 至 191 字元。');
    }
    const retainedActor = source.actor?.trim();
    const currentActor = sessionClient.getUser()?.username.trim() ?? '';
    if (retainedActor !== undefined && (!retainedActor || retainedActor !== currentActor)) {
      throw new Error('登入管理員已變更；不得以原取消命令重新套用。');
    }
    const raw = await transport.post(
      `/api/v1/orders/${encodeURIComponent(caseNo)}/cancellation/apply`,
      OrderCancellationApplyPayloadSchema.parse(payload),
      options(source.signal, {
        'Idempotency-Key': idempotencyKey,
        'X-Correlation-ID': `orders-cancellation-apply-${caseNo}-${Date.now()}`,
      }),
    );
    const result = decode(OrderCancellationReceiptSchema, raw);
    if (result.case_no !== caseNo) throw new Error('訂單取消收據案件識別不一致。');
    notifyCaseAccountingChanged(caseNo);
    return result;
  },
};
