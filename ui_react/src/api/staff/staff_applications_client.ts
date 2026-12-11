import { z } from 'zod';
import { sessionClient } from '../auth/session_client';
import { decodeEnvelope } from '../shared/runtime_decoder';
import { transport } from '../shared/transport';
import { ApiDecodeError, ApiHttpError } from '../shared/typed_errors';

const text = z.string();
const nullableText = text.nullable();
const version = z.number().int().nonnegative();
const status = z.enum(['pending', 'approving', 'approved', 'rejected', 'expired']);
const summaryFields = {
  id: text.min(1), status, version, name: nullableText, bank_account_masked: nullableText, submitted_at: text,
};
const profile = z.strictObject({
  name: text, identity_card: text, birthday: text, phone: text, tel: nullableText, tel_ext: nullableText, email: text,
  city: text, zip_code: nullableText, address: text, education: nullableText, emergency_contact_name: nullableText,
  emergency_contact_phone: nullableText,
});
const bank = z.strictObject({ bank_code: text, branch_code: text, account_no: text, account_holder: text });
const preferences = z.strictObject({
  service_regions: z.array(text), service_hours: z.array(z.union([z.literal(4), z.literal(8)])),
  preferred_start_times: z.array(text), min_days: version.nullable(), max_days: version.nullable(),
  rest_schedule: z.array(text), baby_types: z.array(text), holiday_availability: z.array(text),
  transportation: z.array(text), notes: nullableText,
});
const StaffApplicationSummarySchema = z.strictObject(summaryFields);
export const StaffApplicationPageSchema = z.strictObject({
  items: z.array(StaffApplicationSummarySchema), pending_count: version,
});
export const StaffApplicationDetailSchema = z.strictObject({
  ...summaryFields,
  application: z.strictObject({ profile, bank, preferences }).nullable(),
  suggested_union_no: nullableText, reason: nullableText, approved_union_no: nullableText,
});
export const StaffApplicationReceiptSchema = z.strictObject({ id: summaryFields.id, status, version });
export const StaffApplicationUnionNumberSchema = z.strictObject({ union_no: text, available: z.boolean() });

export type StaffApplicationPage = z.infer<typeof StaffApplicationPageSchema>;
export type StaffApplicationDetail = z.infer<typeof StaffApplicationDetailSchema>;
export type StaffApplicationFilter = 'pending' | 'processed';
export type StaffApplicationDecision =
  | { type: 'approve'; expected_version: number; union_no: string }
  | { type: 'reject'; expected_version: number; reason: string };

const ROOT = '/api/v1/admin/staff-applications';
const pathFor = (id: string) => `${ROOT}/${encodeURIComponent(id)}`;
function options(signal?: AbortSignal) {
  const token = sessionClient.getToken();
  if (!token) throw new ApiHttpError(401, 'staff_application_session_required', '請先登入再管理新月嫂申請。');
  return { token, signal, cache: 'no-store' as const };
}

function parseResponse<T extends z.ZodType>(schema: T, raw: unknown): z.output<T> {
  try {
    return decodeEnvelope(schema, raw);
  } catch (error) {
    if (error instanceof ApiDecodeError) {
      throw new ApiDecodeError('新月嫂申請的回應格式異常。', error.issues);
    }
    throw error;
  }
}

export const staffApplicationsClient = {
  async list(filter: StaffApplicationFilter, signal?: AbortSignal) {
    return parseResponse(StaffApplicationPageSchema,
      await transport.get<unknown>(ROOT, { ...options(signal), params: { status: filter } }));
  },
  async detail(id: string, signal?: AbortSignal) {
    const result = parseResponse(StaffApplicationDetailSchema,
      await transport.get<unknown>(pathFor(id), options(signal)));
    if (result.id !== id) throw new ApiDecodeError('新月嫂申請詳情與所選申請不相符。');
    return result;
  },
  async unionNumberAvailability(unionNo: string, signal?: AbortSignal) {
    return parseResponse(StaffApplicationUnionNumberSchema,
      await transport.get<unknown>(`${ROOT}/union-number-availability`, {
        ...options(signal), params: { union_no: unionNo },
      }));
  },
  async decide(id: string, decision: StaffApplicationDecision) {
    const { type, ...body } = decision;
    const result = parseResponse(StaffApplicationReceiptSchema,
      await transport.post<unknown>(`${pathFor(id)}/${type}`, body, options()));
    if (result.id !== id || result.status !== (type === 'approve' ? 'approved' : 'rejected')) {
      throw new ApiDecodeError('審核回執與送出的操作不相符。');
    }
    return result;
  },
};
