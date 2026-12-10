import { z } from 'zod';
import { JobCommandTypeSchema } from './job_observation_schemas';

const FailureSchema = z.strictObject({
  kind: z.literal('failure'), schema_version: z.literal(1),
  error: z.strictObject({
    category: z.enum(['validation', 'forbidden', 'not_found', 'conflict', 'domain_blocked', 'idempotency_mismatch', 'unavailable', 'internal']),
    code: z.string().min(1).max(128), message: z.string().min(1).max(512), retryable: z.boolean(),
    correlation_id: z.string().min(1).max(255).nullish().default(null), domain_blockers: z.array(z.string()).default([]),
  }),
});
const SuccessSchema = z.strictObject({ kind: z.literal('success'), schema_version: z.literal(1), result_reference: z.string().min(1).max(191) });
export const JobResponseSchema = z.strictObject({
  job_id: z.string().min(1).max(191), status: z.enum(['queued', 'running', 'succeeded', 'failed', 'cancelled']),
  command_type: JobCommandTypeSchema, attempt_count: z.number().int().nonnegative(),
  max_attempts: z.number().int().nonnegative(), outcome: z.union([SuccessSchema, FailureSchema]).nullable().default(null),
});
