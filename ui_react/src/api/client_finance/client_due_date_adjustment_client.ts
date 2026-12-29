import { z } from 'zod';
import { sessionClient } from '../auth/session_client';
import { transport } from '../shared/transport';
import { decodePayload } from '../shared/runtime_decoder';
import { ApiDecodeError, ApiHttpError } from '../shared/typed_errors';

const dateOnly = z.iso.date();
const accountVersion = z.number().int().nonnegative();
const candidate = z.strictObject({
  obligation_identity: z.string(),
  obligation_type: z.enum(['first', 'second']),
  due_date: dateOnly.nullable(),
});
export const ClientDueDateAdjustmentQuerySchema = z.strictObject({
  case_no: z.string(),
  account_version: accountVersion,
  service_start_date: dateOnly.nullable(),
  candidates: z.array(candidate),
});
export const ClientDueDateAdjustmentReceiptSchema = z.strictObject({
  case_no: z.string(),
  obligation_identity: z.string(),
  old_due_date: dateOnly.nullable(),
  new_due_date: dateOnly,
  resulting_account_version: accountVersion,
  changed: z.boolean(),
  cancelled_reminders: z.number().int().nonnegative(),
});
const envelope = <T extends z.ZodTypeAny>(data: T) => z.strictObject({
  success: z.literal(true), message: z.string(), data, error: z.string().nullable().optional(),
});
export type ClientDueDateAdjustmentQuery = z.infer<typeof ClientDueDateAdjustmentQuerySchema>;
export type ClientDueDateAdjustmentReceipt = z.infer<typeof ClientDueDateAdjustmentReceiptSchema>;
export const ClientDueDateAdjustmentCommandSchema = z.strictObject({
  obligation_identity: z.string().trim().min(1).max(191),
  new_due_date: dateOnly.refine(value => value >= '1000-01-01'),
  expected_account_version: accountVersion,
  reason: z.string().trim().min(1).max(500),
});
export type ClientDueDateAdjustmentCommand = z.infer<typeof ClientDueDateAdjustmentCommandSchema>;

const base = (caseNo: string) => `/api/v1/client-payments/${encodeURIComponent(caseNo)}/due-date-adjustments`;
function options(signal?: AbortSignal) {
  const token = sessionClient.getToken();
  if (!token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
  return { token, signal };
}

export const clientDueDateAdjustmentClient = {
  async query(caseNo: string, signal?: AbortSignal): Promise<ClientDueDateAdjustmentQuery> {
    const result = decodePayload(envelope(ClientDueDateAdjustmentQuerySchema),
      await transport.get(base(caseNo), { ...options(signal), cache: 'no-store' })).data;
    if (result.case_no !== caseNo
      || new Set(result.candidates.map(row => row.obligation_identity)).size !== result.candidates.length) {
      throw new ApiDecodeError('未收到期日調整資料與目前案件不一致。');
    }
    return result;
  },
  async apply(caseNo: string, command: ClientDueDateAdjustmentCommand, key: string): Promise<ClientDueDateAdjustmentReceipt> {
    const result = decodePayload(envelope(ClientDueDateAdjustmentReceiptSchema),
      await transport.post(base(caseNo), ClientDueDateAdjustmentCommandSchema.parse(command), {
        ...options(), headers: { 'Idempotency-Key': key, 'X-Correlation-ID': key },
      })).data;
    if (result.case_no !== caseNo || result.obligation_identity !== command.obligation_identity
      || result.new_due_date !== command.new_due_date
      || result.resulting_account_version !== command.expected_account_version + (result.changed ? 1 : 0)) {
      throw new ApiDecodeError('到期日調整回執與原操作不一致。');
    }
    return result;
  },
};
