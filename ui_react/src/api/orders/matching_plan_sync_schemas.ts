import { z } from 'zod';

const DateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
const PlanIdSchema = z.number().int().positive();
const VersionSchema = z.number().int().nonnegative();

export const MatchingPlanSyncSchema = z.strictObject({
  status: z.enum(['synced', 'conflict', 'manual_required', 'unchanged', 'stale']),
  reason: z.string().nullable(),
  expected_service_dates: z.array(DateSchema),
  matching_service_dates: z.array(DateSchema),
  can_align: z.boolean(),
  requires_date_reconfirmation: z.boolean().optional(),
  accounting_freeze_reminder: z.string().nullish(),
  accounting_due_date_account_version: z.number().int().min(0).nullish(),
  plan_id: PlanIdSchema.nullable(),
  plan_version: VersionSchema.nullable(),
  matching_segment_id: PlanIdSchema.nullable(),
});
export type MatchingPlanSync = z.infer<typeof MatchingPlanSyncSchema>;

export const MatchingPlanSyncPayloadSchema = z.strictObject({
  expected_order_version: VersionSchema,
  expected_plan_id: PlanIdSchema,
  expected_plan_version: VersionSchema,
});
export type MatchingPlanSyncPayload = z.infer<typeof MatchingPlanSyncPayloadSchema>;

export function matchingPlanNeedsAttention(sync?: MatchingPlanSync | null): boolean {
  return !!sync && ['stale', 'manual_required', 'conflict'].includes(sync.status);
}

export function matchingPlanSyncRevision(sync?: MatchingPlanSync | null): string {
  return JSON.stringify(sync ?? null);
}

export function matchingPlanSyncResultText(sync?: MatchingPlanSync | null): string {
  if (sync?.status === 'synced' && sync.expected_service_dates.length) {
    return `已同步更新媒合方案區段至 ${sync.expected_service_dates[0]} ～ ${sync.expected_service_dates.at(-1)}。`;
  }
  if (matchingPlanNeedsAttention(sync)) return `媒合方案需核對：${sync?.reason || '目前區段未涵蓋預期日期，請先調整媒合方案再辦理契約。'}`;
  return '';
}
