/**
 * File: matching_plan_communication_client.ts
 * Description: 以正式媒合方案契約建立履歷可靠發送任務或補登決策，嚴格驗證版本與回條 identity。
 */
import { z } from 'zod';
import { sessionClient } from '../auth/session_client';
import { decodePayload } from '../shared/runtime_decoder';
import { transport } from '../shared/transport';
import { ApiHttpError } from '../shared/typed_errors';
import { OrderInformationSectionsSchema } from './order_information_sections_schema';

const IsoDateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);

const CustomerDecisionReceiptSchema = z.strictObject({
  event_id: z.number().int().positive(),
  case_no: z.string().min(1).max(50),
  plan_id: z.number().int().positive(),
  segment_id: z.null(),
  event_key: z.string().min(1).max(191),
  communication_version: z.number().int().nonnegative(),
  source: z.literal('admin'),
  willingness: z.null(),
  customer_decision: z.enum(['accepted', 'declined', 'contact_requested']),
});

const FormalPlanContactStateSchema = z.strictObject({
  plan: z.object({
    id: z.number().int().positive(),
    case_no: z.string().min(1).max(50),
    communication_version: z.number().int().nonnegative(),
    status: z.enum(['proposed', 'accepted']),
    is_active: z.number().int().nullable(),
  }).passthrough(),
  segments: z.array(z.object({
    segment_id: z.number().int().positive(),
    staff_name: z.string().optional(),
    staff_union_no: z.string().max(50).nullable().optional(),
    staff_id: z.number().int().positive().optional(),
    willingness: z.enum(['pending', 'willing', 'unwilling']),
  }).passthrough()).min(1),
  all_willing: z.boolean(),
  prior_matching_confirmation: z.strictObject({
    prior_plan_id: z.number().int().positive(),
    prior_segment_id: z.number().int().positive(),
    prior_customer_decision: z.enum(['accepted', 'declined', 'contact_requested']).nullable(),
    prior_caregiver_willingness: z.enum(['willing', 'unwilling']).nullable(),
  }).nullable().optional(),
  customer_decision: z.enum(['pending', 'accepted', 'declined', 'contact_requested']),
  customer_profiles_status: z.string().nullable(),
  customer_confirmation_status: z.string().nullable().optional(),
  customer_confirmation_task_id: z.number().int().positive().nullable().optional(),
  latest_customer_acceptance_failure: z.strictObject({
    occurred_at: z.string().min(1),
    reason: z.string().min(1),
  }).nullable().optional(),
  customer_profiles_manual_confirmation: z.strictObject({
    event_ids: z.array(z.number().int().positive()).min(1).max(4),
    confirmation_method: z.enum(['phone', 'in_person', 'paper', 'other']),
    reason: z.string().max(500),
    actor_id: z.string().min(1).max(191),
    preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
  }).nullable().optional().default(null),
});

const CaregiverWillingnessReceiptSchema = z.strictObject({
  event_id: z.number().int().positive(),
  case_no: z.string().min(1).max(50),
  plan_id: z.number().int().positive(),
  segment_id: z.number().int().positive(),
  event_key: z.string().min(1).max(191),
  communication_version: z.number().int().nonnegative(),
  source: z.literal('admin'),
  willingness: z.enum(['willing', 'unwilling']),
  customer_decision: z.null(),
});

const CustomerProfilesNotificationReceiptSchema = z.strictObject({
  intent_id: z.number().int().positive(),
  line_delivery_task_id: z.number().int().positive().nullable(),
  delivery_status: z.enum(['pending', 'projected', 'failed', 'cancelled']),
  notification_kind: z.literal('customer_profiles'),
}).superRefine((receipt, context) => {
  if (receipt.delivery_status === 'projected' && receipt.line_delivery_task_id === null) {
    context.addIssue({
      code: z.ZodIssueCode.custom,
      path: ['line_delivery_task_id'],
      message: '已投影的履歷發送任務必須有 LINE task identity。',
    });
  }
});

const CustomerConfirmationInformationSchema = z.strictObject({
  segment_id: z.number().int().positive(),
  staff_id: z.number().int().positive(),
  staff_name: z.string().min(1).max(100),
  text: z.string().min(1).max(5000),
  line_sections: OrderInformationSectionsSchema,
});

const CustomerConfirmationPreviewSchema = z.strictObject({
  case_no: z.string().min(1).max(50),
  plan_id: z.number().int().positive(),
  expected_version: z.number().int().nonnegative(),
  order_information_1_ready: z.boolean(),
  order_information_2_ready: z.boolean(),
  weekly_service_ready: z.boolean(),
  weekly_service_row_count: z.number().int().nonnegative(),
  service_period_start: IsoDateSchema.nullable().optional(),
  service_period_end: IsoDateSchema.nullable().optional(),
  estimated_installments: z.strictObject({
    deposit_amount_ntd: z.number().int().nonnegative(),
    first_payment_amount_ntd: z.number().int().nonnegative(),
    second_payment_amount_ntd: z.number().int().nonnegative(),
    floor_fee_ntd: z.number().int().nonnegative(),
    total_amount_ntd: z.number().int().nonnegative(),
  }).nullable().optional(),
  special_leave_reminders: z.array(z.string().min(1).max(200)).max(366).optional().default([]),
  order_information_1: z.array(CustomerConfirmationInformationSchema),
  order_information_2: z.array(CustomerConfirmationInformationSchema),
  weekly_service_rows: z.array(z.strictObject({
    staff_id: z.number().int().positive().nullable().optional(),
    serial_number: z.number().int().positive(), staff_name: z.string().min(1).max(100),
    week_start_date: IsoDateSchema, week_end_date: IsoDateSchema,
    service_hours_per_day: z.number().positive().max(24).multipleOf(0.5),
    weekly_work_days: z.number().int().min(0).max(7), weekly_hours: z.number().nonnegative().multipleOf(0.5),
    special_leave_text: z.string().max(1000).optional().default(''),
  })),
  caregiver_web_profiles: z.array(z.strictObject({
    staff_id: z.number().int().positive(),
    staff_name: z.string().min(1).max(100),
    admin_preview_url: z.string().regex(/^\/api\/v1\/admin\/staff-web-profile\/[1-9]\d*\/preview$/),
  })).min(1).max(4),
  blockers: z.array(z.string().min(1)),
  send_allowed: z.boolean(),
}).superRefine((preview, context) => {
  const everyComponentReady = preview.order_information_1_ready
    && preview.order_information_2_ready
    && preview.weekly_service_ready;
  if (preview.send_allowed !== (preview.blockers.length === 0 && everyComponentReady)) {
    context.addIssue({ code: z.ZodIssueCode.custom, message: '確認資訊檢查結果不一致。' });
  }
});

const EnvelopeSchema = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: CustomerDecisionReceiptSchema.nullable(),
  error: z.string().nullable(),
});

const ContactStateEnvelopeSchema = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: FormalPlanContactStateSchema.nullable(),
  error: z.string().nullable(),
});

const WillingnessEnvelopeSchema = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: CaregiverWillingnessReceiptSchema.nullable(),
  error: z.string().nullable(),
});

const CustomerProfilesNotificationEnvelopeSchema = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: CustomerProfilesNotificationReceiptSchema.nullable(),
  error: z.string().nullable(),
});

const CustomerConfirmationPreviewEnvelopeSchema = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: CustomerConfirmationPreviewSchema.nullable(),
  error: z.string().nullable(),
});

const ManualCustomerProfilesPreviewSchema = z.strictObject({
  case_no: z.string().min(1).max(50),
  plan_id: z.number().int().positive(),
  expected_version: z.number().int().nonnegative(),
  segment_ids: z.array(z.number().int().positive()).min(1).max(4),
  confirmation_method: z.enum(['phone', 'in_person', 'paper', 'other']),
  reason: z.string().max(500),
  preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
  apply_allowed: z.boolean(),
});

const ManualCustomerProfilesReceiptSchema = z.strictObject({
  case_no: z.string().min(1).max(50),
  plan_id: z.number().int().positive(),
  communication_version: z.number().int().nonnegative(),
  event_ids: z.array(z.number().int().positive()).min(1).max(4),
  confirmation_method: z.enum(['phone', 'in_person', 'paper', 'other']),
  preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
  replayed: z.boolean(),
});

const ManualCustomerProfilesPreviewEnvelopeSchema = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: ManualCustomerProfilesPreviewSchema.nullable(),
  error: z.string().nullable(),
});

const ManualCustomerProfilesReceiptEnvelopeSchema = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: ManualCustomerProfilesReceiptSchema.nullable(),
  error: z.string().nullable(),
});

export type CustomerDecisionReceipt = z.infer<typeof CustomerDecisionReceiptSchema>;
export type CaregiverWillingnessReceipt = z.infer<typeof CaregiverWillingnessReceiptSchema>;
export type FormalPlanContactState = z.infer<typeof FormalPlanContactStateSchema>;
export type CustomerProfilesNotificationReceipt = z.infer<typeof CustomerProfilesNotificationReceiptSchema>;
export type CustomerConfirmationPreview = z.infer<typeof CustomerConfirmationPreviewSchema>;
export type ManualCustomerProfilesPreview = z.infer<typeof ManualCustomerProfilesPreviewSchema>;
export type ManualCustomerProfilesReceipt = z.infer<typeof ManualCustomerProfilesReceiptSchema>;
export type ManualMatchingConfirmationMethod = 'phone' | 'in_person' | 'paper' | 'other';

function canonicalCaseNo(caseNo: string): string {
  const canonical = caseNo.trim();
  if (!canonical || canonical.length > 50) throw new Error('案件編號必須是 1 至 50 字元。');
  return canonical;
}

export const matchingPlanCommunicationClient = {
  async cancelRecommendation(caseNo: string, planId: number, expectedVersion: number, reason: string, eventKey: string, expectedActor: string) {
    const actor = sessionClient.getUser()?.username.trim();
    const token = sessionClient.getToken();
    if (!token || !actor) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    if (actor !== expectedActor) throw new ApiHttpError(409, 'RECOMMENDATION_ACTOR_CHANGED', '請以原操作帳號確認換人結果。');
    const schema = z.strictObject({ success: z.boolean(), message: z.string(), error: z.string().nullable(), data: z.strictObject({ status: z.enum(['cancelled', 'idempotent_replay']), event_id: z.number().int().positive() }).nullable() });
    const decoded = decodePayload(schema, await transport.post(`/api/v1/orders/${encodeURIComponent(canonicalCaseNo(caseNo))}/matching-plans/${planId}/cancel`, {
      actor, reason: reason.trim(), expected_version: expectedVersion, event_key: eventKey,
    }, { token }));
    if (!decoded.success || decoded.data === null) throw new ApiHttpError(409, 'RECOMMENDATION_CANCELLATION_FAILED', decoded.message);
    return decoded.data;
  },
  async queryContactState(caseNo: string, planId: number): Promise<FormalPlanContactState> {
    const canonical = canonicalCaseNo(caseNo);
    const token = sessionClient.getToken();
    if (!Number.isInteger(planId) || planId <= 0) throw new Error('正式媒合方案識別必須是正整數。');
    if (!token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    const decoded = decodePayload(
      ContactStateEnvelopeSchema,
      await transport.get(
        `/api/v1/orders/${encodeURIComponent(canonical)}/matching-plans/${planId}/contact-state`,
        { token },
      ),
    );
    if (!decoded.success || decoded.data === null) {
      throw new ApiHttpError(422, 'MATCHING_CONTACT_STATE_QUERY_FAILED', decoded.error ?? decoded.message, false, decoded);
    }
    if (decoded.data.plan.id !== planId || decoded.data.plan.case_no !== canonical) {
      throw new Error('正式媒合方案聯繫狀態 identity 不一致。');
    }
    return decoded.data;
  },

  async sendCustomerProfiles(
    caseNo: string,
    planId: number,
    expectedVersion: number,
    note: string,
  ): Promise<CustomerProfilesNotificationReceipt> {
    const canonical = canonicalCaseNo(caseNo);
    const actor = sessionClient.getUser()?.username.trim() ?? '';
    const token = sessionClient.getToken();
    const canonicalNote = note.trim();
    if (!Number.isInteger(planId) || planId <= 0) throw new Error('正式媒合方案識別必須是正整數。');
    if (!Number.isInteger(expectedVersion) || expectedVersion < 0) throw new Error('正式媒合方案版本無效，請重新載入。');
    if (!actor || !token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    if (!canonicalNote || canonicalNote.length > 1000) throw new Error('請填寫 1 至 1000 字的履歷傳送備註。');
    const decoded = decodePayload(
      CustomerProfilesNotificationEnvelopeSchema,
      await transport.post(
        `/api/v1/orders/${encodeURIComponent(canonical)}/matching-plans/${planId}/resumes`,
        {
          actor,
          event_key: `orders-customer-profiles-${planId}-${crypto.randomUUID()}`,
          expected_version: expectedVersion,
          note: canonicalNote,
        },
        { token },
      ),
    );
    if (!decoded.success || decoded.data === null) {
      throw new ApiHttpError(422, 'CUSTOMER_PROFILES_SEND_FAILED', decoded.error ?? decoded.message, false, decoded);
    }
    return decoded.data;
  },

  async sendCustomerConfirmation(
    caseNo: string,
    planId: number,
    expectedVersion: number,
    note: string,
    eventKey: string,
  ): Promise<CustomerProfilesNotificationReceipt> {
    const canonical = canonicalCaseNo(caseNo);
    const actor = sessionClient.getUser()?.username.trim() ?? '';
    const token = sessionClient.getToken();
    const canonicalNote = note.trim();
    if (!Number.isInteger(planId) || planId <= 0) throw new Error('正式媒合方案識別必須是正整數。');
    if (!Number.isInteger(expectedVersion) || expectedVersion < 0) throw new Error('正式媒合方案版本無效，請重新載入。');
    if (!actor || !token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    if (!canonicalNote || canonicalNote.length > 1000) throw new Error('請填寫 1 至 1000 字的確認資訊備註。');
    if (!eventKey.trim() || eventKey.length > 100) throw new Error('確認資訊操作識別無效，請重新載入。');
    const decoded = decodePayload(
      CustomerProfilesNotificationEnvelopeSchema,
      await transport.post(
        `/api/v1/orders/${encodeURIComponent(canonical)}/matching-plans/${planId}/customer-confirmation`,
        { actor, event_key: eventKey, expected_version: expectedVersion, note: canonicalNote },
        { token },
      ),
    );
    if (!decoded.success || decoded.data === null) {
      throw new ApiHttpError(422, 'CUSTOMER_CONFIRMATION_SEND_FAILED', decoded.error ?? decoded.message, false, decoded);
    }
    return decoded.data;
  },

  async previewCustomerConfirmation(
    caseNo: string,
    planId: number,
    expectedVersion: number,
    options?: { signal?: AbortSignal },
  ): Promise<CustomerConfirmationPreview> {
    const canonical = canonicalCaseNo(caseNo);
    const token = sessionClient.getToken();
    if (!Number.isInteger(planId) || planId <= 0) throw new Error('正式媒合方案識別必須是正整數。');
    if (!Number.isInteger(expectedVersion) || expectedVersion < 0) throw new Error('正式媒合方案版本無效，請重新載入。');
    if (!token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    const decoded = decodePayload(
      CustomerConfirmationPreviewEnvelopeSchema,
      await transport.get(
        `/api/v1/orders/${encodeURIComponent(canonical)}/matching-plans/${planId}/customer-confirmation/preview?expected_version=${expectedVersion}`,
        { token, signal: options?.signal },
      ),
    );
    if (!decoded.success || decoded.data === null) {
      throw new ApiHttpError(422, 'CUSTOMER_CONFIRMATION_PREVIEW_FAILED', decoded.error ?? decoded.message, false, decoded);
    }
    if (decoded.data.case_no !== canonical || decoded.data.plan_id !== planId
      || decoded.data.expected_version !== expectedVersion) {
      throw new Error('客戶確認資訊檢查 identity 不一致。');
    }
    return decoded.data;
  },

  async previewManualCustomerProfiles(
    caseNo: string,
    planId: number,
    expectedVersion: number,
    confirmationMethod: ManualMatchingConfirmationMethod,
    reason: string,
  ): Promise<ManualCustomerProfilesPreview> {
    const canonical = canonicalCaseNo(caseNo);
    const actor = sessionClient.getUser()?.username.trim() ?? '';
    const token = sessionClient.getToken();
    const canonicalReason = reason.trim();
    if (!actor || !token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    if (canonicalReason.length > 500) throw new Error('人工送達依據最多 500 字。');
    const decoded = decodePayload(
      ManualCustomerProfilesPreviewEnvelopeSchema,
      await transport.post(
        `/api/v1/orders/${encodeURIComponent(canonical)}/matching-plans/${planId}/resumes/manual-confirmation/preview`,
        { actor, expected_version: expectedVersion, confirmation_method: confirmationMethod, reason: canonicalReason },
        { token },
      ),
    );
    if (!decoded.success || decoded.data === null) {
      throw new ApiHttpError(422, 'MANUAL_CUSTOMER_PROFILES_PREVIEW_FAILED', decoded.error ?? decoded.message, false, decoded);
    }
    if (decoded.data.case_no !== canonical || decoded.data.plan_id !== planId || decoded.data.expected_version !== expectedVersion) {
      throw new Error('客戶履歷人工送達 Preview identity 不一致。');
    }
    return decoded.data;
  },

  async applyManualCustomerProfiles(
    preview: ManualCustomerProfilesPreview,
  ): Promise<ManualCustomerProfilesReceipt> {
    const canonical = canonicalCaseNo(preview.case_no);
    const actor = sessionClient.getUser()?.username.trim() ?? '';
    const token = sessionClient.getToken();
    if (!actor || !token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    const decoded = decodePayload(
      ManualCustomerProfilesReceiptEnvelopeSchema,
      await transport.post(
        `/api/v1/orders/${encodeURIComponent(canonical)}/matching-plans/${preview.plan_id}/resumes/manual-confirmation`,
        {
          actor,
          expected_version: preview.expected_version,
          confirmation_method: preview.confirmation_method,
          reason: preview.reason,
          preview_fingerprint: preview.preview_fingerprint,
          event_key: `orders-customer-profiles-manual-${preview.plan_id}-${crypto.randomUUID()}`,
        },
        { token },
      ),
    );
    if (!decoded.success || decoded.data === null) {
      throw new ApiHttpError(422, 'MANUAL_CUSTOMER_PROFILES_APPLY_FAILED', decoded.error ?? decoded.message, false, decoded);
    }
    if (decoded.data.case_no !== canonical || decoded.data.plan_id !== preview.plan_id || decoded.data.preview_fingerprint !== preview.preview_fingerprint) {
      throw new Error('客戶履歷人工送達 receipt identity 不一致。');
    }
    return decoded.data;
  },

  async recordFormalPlanWillingness(
    caseNo: string,
    planId: number,
    segmentId: number,
    expectedVersion: number,
    reason: string,
    eventKey?: string,
    expectedActor?: string,
    willingness: 'willing' | 'unwilling' = 'willing',
  ): Promise<CaregiverWillingnessReceipt> {
    const canonical = canonicalCaseNo(caseNo);
    const actor = sessionClient.getUser()?.username.trim() ?? '';
    const token = sessionClient.getToken();
    const canonicalReason = reason.trim();
    const canonicalEventKey = eventKey?.trim() || `orders-formal-plan-willingness-${planId}-${segmentId}-${crypto.randomUUID()}`;
    if (!Number.isInteger(planId) || planId <= 0 || !Number.isInteger(segmentId) || segmentId <= 0) throw new Error('正式媒合方案或區段識別無效。');
    if (!Number.isInteger(expectedVersion) || expectedVersion < 0) throw new Error('正式媒合方案版本無效，請重新載入。');
    if (!actor || !token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    if (expectedActor !== undefined && expectedActor.trim() !== actor) {
      throw new ApiHttpError(409, 'FORMAL_MANUAL_RESPONSE_ACTOR_CHANGED', '目前登入帳號與原正式人工回覆不一致。');
    }
    if (canonicalReason.length > 500) throw new Error('月嫂確認依據最多 500 字。');
    if (canonicalEventKey.length > 100) throw new Error('月嫂意願操作識別無效，請重新載入。');
    const decoded = decodePayload(
      WillingnessEnvelopeSchema,
      await transport.put(
        `/api/v1/orders/${encodeURIComponent(canonical)}/matching-plans/${planId}/segments/${segmentId}/willingness`,
        {
          actor,
          event_key: canonicalEventKey,
          willingness,
          expected_version: expectedVersion,
          reason: canonicalReason,
        },
        { token },
      ),
    );
    if (!decoded.success || decoded.data === null) {
      throw new ApiHttpError(422, 'FORMAL_PLAN_WILLINGNESS_FAILED', decoded.error ?? decoded.message, false, decoded);
    }
    if (decoded.data.case_no !== canonical
      || decoded.data.plan_id !== planId
      || decoded.data.segment_id !== segmentId
      || decoded.data.event_key !== canonicalEventKey
      || decoded.data.communication_version !== expectedVersion + 1
      || decoded.data.source !== 'admin'
      || decoded.data.willingness !== willingness
      || decoded.data.customer_decision !== null) {
      throw new Error('月嫂意願回條 identity 不一致，請重新讀取。');
    }
    return decoded.data;
  },

  async recordCustomerDecision(
    caseNo: string,
    planId: number,
    expectedVersion: number,
    decision: 'accepted' | 'declined' | 'contact_requested',
    reason: string,
    eventKey?: string,
    expectedActor?: string,
  ): Promise<CustomerDecisionReceipt> {
    const canonical = canonicalCaseNo(caseNo);
    const actor = sessionClient.getUser()?.username.trim() ?? '';
    const token = sessionClient.getToken();
    const canonicalReason = reason.trim();
    const canonicalEventKey = eventKey?.trim() || `orders-customer-decision-${planId}-${crypto.randomUUID()}`;
    if (!Number.isInteger(planId) || planId <= 0) throw new Error('正式媒合方案識別必須是正整數。');
    if (!Number.isInteger(expectedVersion) || expectedVersion < 0) throw new Error('正式媒合方案版本無效，請重新載入。');
    if (!actor || !token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
    if (expectedActor !== undefined && expectedActor.trim() !== actor) {
      throw new ApiHttpError(409, 'FORMAL_MANUAL_RESPONSE_ACTOR_CHANGED', '目前登入帳號與原正式人工回覆不一致。');
    }
    if (canonicalReason.length > 500) throw new Error('客戶決策依據最多 500 字。');
    if (canonicalEventKey.length > 100) throw new Error('客戶決策操作識別無效，請重新載入。');

    const decoded = decodePayload(
      EnvelopeSchema,
      await transport.put(
        `/api/v1/orders/${encodeURIComponent(canonical)}/matching-plans/${planId}/customer-decision`,
        {
          actor,
          event_key: canonicalEventKey,
          decision,
          expected_version: expectedVersion,
          reason: canonicalReason,
        },
        { token },
      ),
    );
    if (!decoded.success || decoded.data === null) {
      throw new ApiHttpError(422, 'MATCHING_CUSTOMER_DECISION_FAILED', decoded.error ?? decoded.message, false, decoded);
    }
    if (decoded.data.communication_version !== expectedVersion + 1) {
      throw new Error('客戶決策回條版本倒退或跳號，請重新載入。');
    }
    if (decoded.data.case_no !== canonical
      || decoded.data.plan_id !== planId
      || decoded.data.segment_id !== null
      || decoded.data.event_key !== canonicalEventKey
      || decoded.data.source !== 'admin'
      || decoded.data.willingness !== null
      || decoded.data.customer_decision !== decision) {
      throw new Error('客戶決策回條 identity 不一致，請重新讀取。');
    }
    return decoded.data;
  },
};
