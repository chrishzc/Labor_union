import { z } from 'zod';

const DateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
const PlanIdSchema = z.number().int().positive();
const VersionSchema = z.number().int().nonnegative();

export const MatchingPlanSyncSchema = z.strictObject({
  status: z.enum(['synced', 'conflict', 'manual_required', 'unchanged', 'stale']),
  reason: z.string().nullable(),
  reason_code: z.string().nullable().optional(),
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


const matchingPlanReasonCodes = [
  'order_dates_incomplete', 'multi_caregiver_or_missing_segments', 'signing_or_commitment_locked',
  'confirmed_dates_mismatch', 'caregiver_schedule_conflict', 'lock_or_plan_inconsistent', 'dates_out_of_sync',
] as const;

type MatchingPlanReason = typeof matchingPlanReasonCodes[number] | 'legacy_signing_date_locked';
type MatchingPlanNextStep = {
  work: 'service' | 'intake' | 'contracts' | 'recommendation';
  label: string;
  guidance: string;
};

function matchingPlanReason(sync: MatchingPlanSync): MatchingPlanReason | undefined {
  const reasonCode = matchingPlanReasonCodes.find(code => code === sync.reason_code);
  if (reasonCode) return reasonCode;
  const reason = sync.reason ?? '';
  // Older responses did not distinguish a manually registered date from a
  // real signing commitment. Inspect the signing state without assuming it.
  if (reason.includes('已登錄簽約日')) return 'legacy_signing_date_locked';
  if (reason.includes('已進入簽約') || reason.includes('已確認服務')) return 'signing_or_commitment_locked';
  if (sync.status === 'conflict') return 'caregiver_schedule_conflict';
  if (sync.requires_date_reconfirmation || /重新確認服務日期|確認日期需要重新確認/.test(reason)) return 'confirmed_dates_mismatch';
  if (/訂單服務日期或排休方式尚未完整|新服務時段不完整/.test(reason)) return 'order_dates_incomplete';
  if (/多月嫂或缺少區段/.test(reason)) return 'multi_caregiver_or_missing_segments';
  if (/檔期鎖|既有區段不一致/.test(reason)) return 'lock_or_plan_inconsistent';
  if (sync.status === 'stale') return 'dates_out_of_sync';
}

export function matchingPlanSyncNextStep(sync: MatchingPlanSync): MatchingPlanNextStep {
  switch (matchingPlanReason(sync)) {
    case 'confirmed_dates_mismatch':
      return {work: 'service', label: '前往確認服務日期', guidance: '請先重新確認服務日期，再同步媒合方案。'};
    case 'order_dates_incomplete':
      return {work: 'intake', label: '前往核對服務需求', guidance: '請先核對並補齊服務需求。'};
    case 'signing_or_commitment_locked':
      return {work: 'contracts', label: '前往查看契約與簽署', guidance: '已送簽或已確認服務，不可自動變更媒合方案，請至契約與簽署核對目前狀態。'};
    case 'legacy_signing_date_locked':
      return {work: 'contracts', label: '前往查看契約與簽署', guidance: '請先至契約與簽署核對目前簽署狀態。'};
    case 'caregiver_schedule_conflict':
      return {work: 'recommendation', label: '前往調整媒合方案', guidance: '請確認新服務日期或至推薦頁辦理換人。'};
    case 'multi_caregiver_or_missing_segments':
      return {work: 'recommendation', label: '前往調整媒合方案', guidance: '請至推薦頁核對各月嫂的服務區段。'};
    case 'lock_or_plan_inconsistent':
      return {work: 'recommendation', label: '前往調整媒合方案', guidance: '請至推薦頁核對媒合方案與檔期鎖。'};
    default:
      return {work: 'recommendation', label: '前往調整媒合方案', guidance: '請至推薦頁核對媒合方案及檔期。'};
  }
}

export function matchingPlanSyncResultText(sync?: MatchingPlanSync | null): string {
  if (sync?.status === 'synced' && sync.expected_service_dates.length) {
    return `已同步更新媒合方案區段至 ${sync.expected_service_dates[0]} ～ ${sync.expected_service_dates.at(-1)}。`;
  }
  if (matchingPlanNeedsAttention(sync)) return `媒合方案需核對：${sync?.reason || '目前媒合方案需要核對，請先確認原因再辦理契約。'}`;
  return '';
}
