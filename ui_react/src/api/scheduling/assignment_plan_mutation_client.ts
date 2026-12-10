/**
 * File: assignment_plan_mutation_client.ts
 * Description: 嚴格處理正式排班 Preview、durable Apply 與 terminal outcome。
 */
import { z } from 'zod';
import { sessionClient } from '../auth/session_client';
import { JobResponseSchema } from '../jobs/job_response_schemas';
import { transport, type RequestOptions } from '../shared/transport';
import { ApiDecodeError, ApiHttpError } from '../shared/typed_errors';

const IsoDateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
const FingerprintSchema = z.string().regex(/^[0-9a-f]{64}$/);
const SegmentInputSchema = z.strictObject({
  staff_id: z.number().int().positive(),
  assigned_start_date: IsoDateSchema,
  assigned_end_date: IsoDateSchema,
  official_service_dates: z.array(IsoDateSchema).min(1),
});
const PreviewAssignmentSchema = SegmentInputSchema.extend({
  assignment_id: z.number().int().positive().nullable(),
  candidate_key: z.string().nullable(),
  sequence: z.number().int().positive(),
  actual_hours: z.number().nonnegative().multipleOf(0.5).nullable(),
  lineage_source_assignment_ids: z.array(z.number().int().positive()),
});
export const AssignmentPlanPreviewSchema = z.object({
  case_no: z.string().min(1).max(50),
  order_version: z.number().int().nonnegative(),
  scheduling_version: z.number().int().nonnegative(),
  scheduling_generation: z.number().int().nonnegative(),
  client_finance_version: z.number().int().nonnegative(),
  payroll_version: z.number().int().nonnegative(),
  cancelled_assignment_ids: z.array(z.number().int().positive()),
  assignments: z.array(PreviewAssignmentSchema).min(1).max(4),
  buffers: z.array(z.record(z.string(), z.unknown())),
  client_finance_impact: z.record(z.string(), z.unknown()),
  payroll_impact: z.record(z.string(), z.unknown()),
  orders_impact: z.record(z.string(), z.unknown()),
  preview_fingerprint: FingerprintSchema,
  accounting_freeze_reminder: z.string().nullish(),
}).strict();
export const AssignmentPlanApplyAcceptedSchema = z.strictObject({ job_id: z.string().min(1).max(191), status_url: z.string().min(1) });
const envelope = <T extends z.ZodTypeAny>(schema: T) => z.object({ success: z.boolean(), message: z.string(), data: schema.nullable(), error: z.string().nullable().optional() }).passthrough();

export type AssignmentPlanSegmentInput = z.infer<typeof SegmentInputSchema>;
export type AssignmentPlanPreview = z.infer<typeof AssignmentPlanPreviewSchema>;
export type AssignmentPlanJob = z.infer<typeof JobResponseSchema> & {
  command_type: 'assignment_plan_apply';
};
export interface AssignmentPlanCommandIdentity {
  idempotencyKey: string;
  correlationId: string;
}

function options(command?: AssignmentPlanCommandIdentity): RequestOptions {
  const token = sessionClient.getToken();
  if (!token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
  const headers: Record<string, string> = { 'X-Correlation-ID': command?.correlationId ?? `assignment-plan-${crypto.randomUUID()}` };
  if (command?.idempotencyKey) headers['Idempotency-Key'] = command.idempotencyKey;
  return { token, headers };
}

function decode<T>(schema: z.ZodType<T>, raw: unknown, operation: string): T {
  const parsed = envelope(schema).safeParse(raw);
  if (!parsed.success) throw new ApiDecodeError(`正式排班${operation}回應結構異常。`, parsed.error.issues.map((issue) => ({ path: issue.path.join('.'), message: issue.message, code: issue.code })), raw);
  if (!parsed.data.success || parsed.data.data === null) throw new ApiHttpError(422, 'ASSIGNMENT_PLAN_EMPTY_RESPONSE', parsed.data.error ?? parsed.data.message, false, raw);
  return parsed.data.data as T;
}

export const assignmentPlanMutationClient = {
  async preview(caseNo: string, segments: AssignmentPlanSegmentInput[], signal?: AbortSignal): Promise<AssignmentPlanPreview> {
    const raw = await transport.post<unknown>(`/api/v1/orders/${encodeURIComponent(caseNo)}/assignment-plan/preview`, { segments: SegmentInputSchema.array().min(1).max(4).parse(segments) }, { ...options(), ...(signal ? { signal } : {}) });
    const result = decode(AssignmentPlanPreviewSchema, raw, 'Preview');
    if (result.case_no !== caseNo) throw new ApiDecodeError('正式排班 Preview 案件 identity 不一致。');
    return result;
  },
  async apply(caseNo: string, segments: AssignmentPlanSegmentInput[], preview: AssignmentPlanPreview, reason: string, command: AssignmentPlanCommandIdentity): Promise<{ job_id: string; status_url: string }> {
    const raw = await transport.post<unknown>(`/api/v1/orders/${encodeURIComponent(caseNo)}/assignment-plan/apply`, {
      segments,
      expected_order_version: preview.order_version,
      expected_scheduling_version: preview.scheduling_version,
      expected_client_finance_version: preview.client_finance_version,
      expected_payroll_version: preview.payroll_version,
      preview_fingerprint: preview.preview_fingerprint,
      reason: reason.trim(),
    }, options(command));
    return decode(AssignmentPlanApplyAcceptedSchema, raw, 'Apply');
  },
  async queryJob(jobId: string): Promise<AssignmentPlanJob> {
    const raw = await transport.get<unknown>(`/api/v1/jobs/${encodeURIComponent(jobId)}`, options());
    const result = decode(JobResponseSchema, raw, '工作結果');
    if (result.command_type !== 'assignment_plan_apply') throw new ApiDecodeError('正式排班 Job 類型不一致。');
    if (result.job_id !== jobId) throw new ApiDecodeError('正式排班 Job identity 不一致。');
    return { ...result, command_type: result.command_type };
  },
};
