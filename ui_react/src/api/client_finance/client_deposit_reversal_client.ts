import { z } from 'zod';
import { sessionClient } from '../auth/session_client';
import { transport } from '../shared/transport';
import { decodePayload } from '../shared/runtime_decoder';
import { ApiDecodeError, ApiHttpError } from '../shared/typed_errors';

const amount = z.number().int().nonnegative();
const positiveAmount = z.number().int().positive();
const dateOnly = z.iso.date();
const fingerprint = z.string().regex(/^[0-9a-f]{64}$/);
const id = z.number().int().positive();
const lifecycleImpact = z.strictObject({
  lifecycle_intent: z.literal('deposit_reversed'),
  block_enter_service: z.boolean(),
  preserve_service_state: z.boolean(),
  require_actual_start_reconfirmation: z.boolean(),
  anomaly_code: z.string().nullable(),
  fingerprint,
});
export const DepositReversalCandidatesSchema = z.strictObject({
  case_no: z.string(),
  account_version: amount.nullable(),
  deposit_nominal_ntd: amount.nullable(),
  deposit_received_ntd: amount.nullable(),
  deposit_due_ntd: amount.nullable(),
  deposit_settled: z.boolean().nullable(),
  candidates: z.array(z.strictObject({
    original_ledger_entry_id: id, occurred_on: dateOnly, amount_ntd: positiveAmount,
  })),
});
export const DepositReversalPreviewSchema = z.strictObject({
  account_version: amount,
  candidate: z.strictObject({
    case_no: z.string(),
    deposit_obligation_identity: z.string(),
    original_ledger_entry_id: id,
    reversal_amount_ntd: positiveAmount,
    reversed_settlement_identity: fingerprint.nullable(),
    reversal_occurred_on: dateOnly,
    resulting_account_version: amount,
    lifecycle_impact: lifecycleImpact.nullable(),
    fingerprint,
    contracted_amount_ntd: positiveAmount,
    before_amount_due_ntd: amount,
    after_amount_due_ntd: positiveAmount,
    after_net_received_ntd: amount,
  }),
  preview_fingerprint: fingerprint,
});
export const DepositReversalReceiptSchema = z.strictObject({
  case_no: z.string(), account_version: amount, original_ledger_entry_id: id,
  reversal_amount_ntd: positiveAmount,
  lifecycle_intent: z.literal('deposit_reversed').nullable(),
  anomaly_code: z.string().nullable(),
});
export const DepositReversalSelectionSchema = z.strictObject({
  original_ledger_entry_id: id,
  reversal_occurred_on: dateOnly.refine(value => value >= '1000-01-01'),
});
export const DepositReversalCommandSchema = DepositReversalSelectionSchema.extend({
  expected_account_version: amount,
  preview_fingerprint: fingerprint,
  reason: z.string().trim().min(1).max(500),
});
export type DepositReversalCandidates = z.infer<typeof DepositReversalCandidatesSchema>;
export type DepositReversalPreview = z.infer<typeof DepositReversalPreviewSchema>;
export type DepositReversalReceipt = z.infer<typeof DepositReversalReceiptSchema>;
export type DepositReversalSelection = z.infer<typeof DepositReversalSelectionSchema>;
export type DepositReversalCommand = z.infer<typeof DepositReversalCommandSchema>;
const envelope = <T extends z.ZodTypeAny>(data: T) => z.strictObject({
  success: z.literal(true), message: z.string(), data, error: z.string().nullable().optional(),
});
const base = (caseNo: string) => `/api/v1/orders/${encodeURIComponent(caseNo)}/client-finance/deposit-reversal`;
function options(signal?: AbortSignal) {
  const token = sessionClient.getToken();
  if (!token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
  return { token, signal };
}
export const clientDepositReversal = {
  async candidates(caseNo: string, signal?: AbortSignal): Promise<DepositReversalCandidates> {
    const value = decodePayload(envelope(DepositReversalCandidatesSchema),
      await transport.get(base(caseNo) + '/candidates', { ...options(signal), cache: 'no-store' })).data;
    if (value.case_no !== caseNo
      || new Set(value.candidates.map(row => row.original_ledger_entry_id)).size !== value.candidates.length
      || (value.candidates.length > 0 && (value.account_version === null || value.deposit_nominal_ntd === null || value.deposit_nominal_ntd <= 0
        || value.deposit_received_ntd === null || value.deposit_due_ntd === null || value.deposit_settled === null))) {
      throw new ApiDecodeError('訂金沖正候選資料不一致。');
    }
    return value;
  },
  async preview(caseNo: string, selection: DepositReversalSelection, signal?: AbortSignal): Promise<DepositReversalPreview> {
    const value = decodePayload(envelope(DepositReversalPreviewSchema),
      await transport.post(base(caseNo) + '/preview', DepositReversalSelectionSchema.parse(selection), options(signal))).data;
    const row = value.candidate;
    if (row.case_no !== caseNo || !row.deposit_obligation_identity || row.original_ledger_entry_id !== selection.original_ledger_entry_id
      || row.reversal_occurred_on !== selection.reversal_occurred_on
      || row.resulting_account_version !== value.account_version + 1
      || row.after_amount_due_ntd !== row.before_amount_due_ntd + row.reversal_amount_ntd
      || row.after_amount_due_ntd + row.after_net_received_ntd !== row.contracted_amount_ntd) {
      throw new ApiDecodeError('訂金沖正預覽與原操作不一致。');
    }
    return value;
  },
  async apply(caseNo: string, command: DepositReversalCommand, key: string): Promise<DepositReversalReceipt> {
    const value = decodePayload(envelope(DepositReversalReceiptSchema),
      await transport.post(base(caseNo) + '/apply', DepositReversalCommandSchema.parse(command), {
        ...options(), headers: { 'Idempotency-Key': key, 'X-Correlation-ID': key },
      })).data;
    if (value.case_no !== caseNo || value.original_ledger_entry_id !== command.original_ledger_entry_id
      || value.account_version !== command.expected_account_version + 1) {
      throw new ApiDecodeError('訂金沖正回執與原操作不一致。');
    }
    return value;
  },
};
