import { z } from 'zod';
import type { BeClassChanges, ClientRegistryDetail } from '../client_registry/client_registry_schemas';
import { sessionClient } from '../auth/session_client';
import { decodePayload } from '../shared/runtime_decoder';
import { transport } from '../shared/transport';

export const RegistrationApplicationViewSchema = z.strictObject({
  registration_id: z.number().int().positive(), version: z.number().int().positive(),
  name: z.string().nullable(), phone: z.string().nullable(), approved: z.boolean(),
  status: z.enum(['pending', 'approving', 'approved', 'rejected', 'expired']),
  submitted_at_utc: z.string().datetime({offset:true}), expires_at_utc: z.string().datetime({offset:true}),
  fields: z.array(z.strictObject({ label: z.string(), value: z.string() })),
  registration_kind: z.enum(['subsidy', 'non_citizen']),
  case_no: z.string().nullable(), approved_at_utc: z.string().nullable(),
  passbook_image_url: z.string().nullable().optional(),
  matched_existing_case_no: z.string().nullable().optional(),
  matched_existing_client_id: z.number().int().positive().nullable().optional(),
  matched_existing_identity_status: z.string().nullable().optional(),
  existing_match_warning: z.string().nullable().optional(),
});
const view = RegistrationApplicationViewSchema;
export const RegistrationApplicationListSchema = z.array(RegistrationApplicationViewSchema);
const envelope = <T extends z.ZodTypeAny>(schema: T) => z.strictObject({
  success: z.literal(true), message: z.string(), data: schema, error: z.null(),
});
export type RegistrationApplication = z.infer<typeof view>;

export type BeClassCopyDetails = Pick<BeClassChanges, 'tel' | 'ext' | 'zip_code' | 'admin_notes'> & Partial<NonNullable<ClientRegistryDetail['order_information']['values']>>;

export interface ManualNonCitizenCaseInput {
  beclass_details?: BeClassCopyDetails;
  mode?: 'new';
  idempotency_key?: string;
  name: string;
  phone: string;
  gender?: string;
  identity_status?: string;
  service_start_date: string;
  service_end_date?: string | null;
  service_days: number;
  service_time: string;
  service_type?: string;
  delivery_type?: string;
  residence_type?: string;
  baby_info: string;
  city?: string;
  address?: string;
  due_month?: string;
  birth_date?: string;
  email: string;
  line_id?: string;
  notes?: string;
  admin_notes?: string;
  requires_cooking?: boolean;
  refund_bank_code: string;
  refund_account_no: string;
  holiday_double_pay?: '是' | '否';
}

export const NonCitizenCaseNumberViewSchema = z.strictObject({
  case_no: z.string(),
  virtual_account: z.string(),
});
const caseNumberView = NonCitizenCaseNumberViewSchema;
export type NonCitizenCaseNumber = z.infer<typeof caseNumberView>;

export const ManualNonCitizenCaseReceiptViewSchema = caseNumberView.extend({
  client_id: z.number().int(),
  message: z.string(),
});
const manualCaseReceiptView = ManualNonCitizenCaseReceiptViewSchema;
export type ManualNonCitizenCaseReceipt = z.infer<typeof manualCaseReceiptView>;

const path = '/api/v1/admin/registration-applications';
const options = () => {
  const token = sessionClient.getToken();
  if (!token) throw new Error('請先登入管理後台。');
  return { token };
};
export const registrationApplicationsClient = {
  async pending(afterId = 0): Promise<RegistrationApplication[]> {
    return decodePayload(envelope(z.array(view)), await transport.get(`${path}?after_id=${afterId}`, options())).data;
  },
  async detail(id: number): Promise<RegistrationApplication> {
    const result = decodePayload(envelope(view), await transport.get(`${path}/${id}`, options())).data;
    if (result.registration_id !== id) throw new Error('申請回應編號不一致。');
    return result;
  },

  async passbookImage(id: number, imagePath: string, signal: AbortSignal): Promise<Blob> {
    const expectedPath = `${path}/${id}/passbook-image`;
    if (!Number.isSafeInteger(id) || id <= 0 || imagePath !== expectedPath) {
      throw new Error('存摺封面連結與申請不一致。');
    }
    const image = await transport.get<Blob>(expectedPath, {
      ...options(), signal, responseType: 'blob', cache: 'no-store',
      headers: { Accept: 'image/jpeg, image/png, image/webp' },
    });
    if (!['image/jpeg', 'image/png', 'image/webp'].includes(image.type) || image.size === 0) {
      throw new Error('存摺封面格式無法讀取。');
    }
    return image;
  },
  async reject(application: RegistrationApplication): Promise<RegistrationApplication> {
    const result = decodePayload(envelope(view), await transport.post(`${path}/${application.registration_id}/reject`,
      { expected_version: application.version }, options())).data;
    if (result.registration_id !== application.registration_id || !['rejected', 'expired'].includes(result.status)) throw new Error('拒絕結果尚未確認，請重新查詢同一筆申請。');
    return result;
  },
  async approve(application: RegistrationApplication): Promise<RegistrationApplication> {
    const result = decodePayload(envelope(view), await transport.post(`${path}/${application.registration_id}/approve`,
      { expected_version: application.version }, options())).data;
    if (result.registration_id !== application.registration_id || !result.approved) throw new Error('核准結果尚未確認，請重新查詢同一筆申請。');
    if (result.registration_kind === 'non_citizen' && (!result.case_no || !result.approved_at_utc)) throw new Error('正式案件尚未確認，請重新查詢同一筆申請。');
    return result;
  },
  async nextNonCitizenNumber(): Promise<NonCitizenCaseNumber> {
    return decodePayload(envelope(caseNumberView), await transport.get(`${path}/manual-non-citizen/next-number`, options())).data;
  },
  async createManualNonCitizen(input: ManualNonCitizenCaseInput): Promise<ManualNonCitizenCaseReceipt> {
    return decodePayload(envelope(manualCaseReceiptView), await transport.post(`${path}/manual-non-citizen`,
      input, options())).data;
  },
};
