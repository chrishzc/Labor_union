/**
 * File: line_identity_schemas.ts
 * Description: 定義 LINE 身分查詢、審核、對象更正、解除與人工維護操作的嚴格 Zod 公開契約。
 */
import { z } from 'zod';

export const LineBindingSubjectTypeSchema = z.enum([
  'customer',
  'staff',
  'admin',
]);

export const LineIdentityBindingStatusSchema = z.enum([
  'unbound',
  'pending_review',
  'bound',
  'revocation_pending',
  'revoked',
]);

export const LineIdentityRevocationStatusSchema = z.enum([
  'pending_menu_reset',
  'menu_reset_failed',
  'completed',
  'manual_completed',
]);

export const LineIdentityReviewTypeSchema = z.enum([
  'client_rebind',
  'staff_verification',
  'admin_binding',
]);

export const LineIdentityReviewStatusSchema = z.enum([
  'pending',
  'approved',
  'rejected',
  'cancelled',
  'expired',
]);

export const LineIdentityReviewDecisionSchema = z.enum([
  'approve',
  'reject',
]);

const NullableDateTimeSchema = z
  .string()
  .datetime({ offset: true, local: true })
  .nullable();

export const LineIdentityBindingSortSchema = z.enum([
  'updated_desc',
  'updated_asc',
  'code_asc',
  'code_desc',
]);

export const LineIdentityRoleCountsSchema = z
  .object({
    staff: z.number().int(),
    customer: z.number().int(),
    admin: z.number().int(),
  })
  .strict();

export const LineIdentityBindingViewSchema = z
  .object({
    line_user_id: z.string(),
    line_display_name: z.string().nullable().optional(),
    friend_status: z.enum(['unknown', 'active', 'blocked']).optional(),
    status: LineIdentityBindingStatusSchema,
    version: z.number().int(),
    subject_type: LineBindingSubjectTypeSchema,
    subject_reference: z.string(),
    subject_name: z.string(),
    subject_display_reference: z.string().nullable().optional(),
    updated_at: NullableDateTimeSchema.optional(),
    revocation_request_id: z.number().int().nullable().optional(),
    revocation_status: LineIdentityRevocationStatusSchema.nullable().optional(),
    revoked_at: NullableDateTimeSchema.optional(),
    rich_menu_sync_status: z.enum(['pending', 'synced', 'failed', 'unverified']).nullable().optional(),
    rich_menu_sync_error_code: z.string().nullable().optional(),
    rich_menu_sync_stale: z.boolean().optional(),
    questionnaire_backfill_warning: z.string().nullable().optional(),
  })
  .strict();

export const LineIdentityBindingPageViewSchema = z
  .object({
    items: z.array(LineIdentityBindingViewSchema),
    total: z.number().int(),
    page: z.number().int(),
    page_size: z.number().int(),
    role_counts: LineIdentityRoleCountsSchema.optional(),
  })
  .strict();

export const LineIdentityRevocationPreviewViewSchema = z
  .object({
    binding: LineIdentityBindingViewSchema,
    default_menu_publication_id: z.number().int().nullable().optional(),
    provider_menu_id: z.string().nullable().optional(),
    blockers: z.array(z.string()),
  })
  .strict();

export const LineIdentityReplacementPreviewViewSchema = z
  .object({
    binding: LineIdentityBindingViewSchema,
    target_subject_reference: z.string(),
    target_subject_name: z.string(),
    blockers: z.array(z.string()),
  })
  .strict();

export const LineIdentityRevocationApplyRequestSchema = z
  .object({
    expected_version: z.number().int().nonnegative(),
    reason: z.string().max(1000),
    idempotency_key: z.string().min(1).max(191),
    correlation_id: z.string().min(1).max(191),
  })
  .strict();

export const LineIdentityBindingActionRequestSchema = z.object({
  expected_version: z.number().int().nonnegative(),
  idempotency_key: z.string().min(1).max(191),
}).strict();

export type LineIdentityBindingActionRequest = z.infer<typeof LineIdentityBindingActionRequestSchema>;
export const LineIdentityDeleteRevokedRequestSchema = LineIdentityBindingActionRequestSchema.extend({
  expected_updated_at: z.string().min(1),
});
export type LineIdentityDeleteRevokedRequest = z.infer<typeof LineIdentityDeleteRevokedRequestSchema>;

export const LineIdentityReplacementApplyRequestSchema = z
  .object({
    expected_version: z.number().int().nonnegative(),
    target_subject_reference: z.string().min(1).max(191),
    reason: z.string().max(1000),
    idempotency_key: z.string().min(1).max(191),
    correlation_id: z.string().min(1).max(191),
  })
  .strict();

export const LineIdentityRevocationActionRequestSchema = z
  .object({
    reason: z.string().max(1000),
  })
  .strict();

export const LineIdentityRevocationRequestViewSchema = z
  .object({
    request_id: z.number().int(),
    line_user_id: z.string(),
    subject_type: LineBindingSubjectTypeSchema,
    subject_reference: z.string(),
    status: LineIdentityRevocationStatusSchema,
    pending_binding_version: z.number().int(),
    publication_id: z.number().int(),
    provider_menu_id: z.string(),
    requested_by_actor_id: z.string(),
    reason: z.string(),
    attempt_count: z.number().int(),
    last_error_code: z.string().nullable().optional(),
    last_error_message: z.string().nullable().optional(),
  })
  .strict();

export const LineIdentityBindingListQuerySchema = z
  .object({
    status: LineIdentityBindingStatusSchema.optional(),
    subject_type: LineBindingSubjectTypeSchema.optional(),
    search: z.string().optional(),
    sort: LineIdentityBindingSortSchema.optional(),
    page: z.number().int().min(1).optional(),
    page_size: z.number().int().min(1).max(100).optional(),
  })
  .strict();

export const LineIdentityReviewViewSchema = z
  .object({
    request_id: z.number().int().positive(),
    review_type: LineIdentityReviewTypeSchema,
    status: LineIdentityReviewStatusSchema,
    version: z.number().int().nonnegative(),
    subject_type: LineBindingSubjectTypeSchema.nullable(),
    subject_reference: z.string().nullable(),
    assigned_admin_id: z.number().int().nullable(),
    due_at: NullableDateTimeSchema,
    line_user_id: z.string(),
    display_name: z.string(),
    current_line_user_id: z.string().nullable().optional(),
    subject_display_reference: z.string().nullable().optional(),
    decision_reason: z.string().nullable(),
    reviewed_by_actor_id: z.string().nullable(),
    reviewed_at: NullableDateTimeSchema,
    created_at: NullableDateTimeSchema,
    outcome: z.enum(['created', 'existing']).nullable().optional(),
    receipt_identity: z.string().nullable().optional(),
  })
  .strict();

export const LineIdentityReviewPageViewSchema = z
  .object({
    items: z.array(LineIdentityReviewViewSchema),
    page: z.number().int().min(1),
    page_size: z.number().int().min(1).max(100),
    total: z.number().int().nonnegative(),
  })
  .strict();

export const LineIdentityReviewApplyViewSchema = LineIdentityReviewViewSchema
  .extend({
    outcome: z.enum(['created', 'existing']),
    receipt_identity: z.string().min(1),
  })
  .strict();

export const LineIdentityReviewSummaryViewSchema = z
  .object({
    pending_total: z.number().int().nonnegative(),
    staff_pending: z.number().int().nonnegative(),
    rebind_pending: z.number().int().nonnegative(),
    processed_today: z.number().int().nonnegative(),
    stale_pending: z.number().int().nonnegative(),
    stale_hours: z.number().int().positive(),
  })
  .strict();

export const LineIdentityReviewListQuerySchema = z
  .object({
    search: z.string().max(191).optional(),
    review_status: LineIdentityReviewStatusSchema.optional(),
    review_type: LineIdentityReviewTypeSchema.optional(),
    page: z.number().int().min(1).optional(),
    page_size: z.number().int().min(1).max(100).optional(),
  })
  .strict();

export const LineIdentityReviewPreviewRequestSchema = z
  .object({
    expected_version: z.number().int().nonnegative(),
    reason: z.string().max(1000),
  })
  .strict();

export const LineIdentityReviewPreviewViewSchema = z
  .object({
    request_id: z.number().int().positive(),
    decision: LineIdentityReviewDecisionSchema,
    before_status: LineIdentityReviewStatusSchema,
    after_status: LineIdentityReviewStatusSchema,
    expected_version: z.number().int().nonnegative(),
    resulting_version: z.number().int().nonnegative(),
    subject_type: LineBindingSubjectTypeSchema.nullable(),
    subject_reference: z.string().nullable(),
    line_user_id: z.string(),
    preview_fingerprint: z.string().min(1),
  })
  .strict();

export const LineIdentityReviewApplyRequestSchema = z
  .object({
    expected_version: z.number().int().nonnegative(),
    idempotency_key: z.string().min(1).max(191),
    reason: z.string().max(1000),
    preview_fingerprint: z.string().min(1),
  })
  .strict();

export function createLineIdentityEnvelopeSchema<T>(
  dataSchema: z.ZodType<T>
) {
  return z
    .object({
      success: z.boolean(),
      message: z.string(),
      data: dataSchema.nullable(),
      error: z.string().nullable(),
    })
    .strict();
}

export type LineBindingSubjectType = z.infer<
  typeof LineBindingSubjectTypeSchema
>;
export type LineIdentityBindingStatus = z.infer<
  typeof LineIdentityBindingStatusSchema
>;
export type LineIdentityRevocationStatus = z.infer<
  typeof LineIdentityRevocationStatusSchema
>;
export type LineIdentityBindingView = z.infer<
  typeof LineIdentityBindingViewSchema
>;
export type LineIdentityBindingPageView = z.infer<
  typeof LineIdentityBindingPageViewSchema
>;
export type LineIdentityRevocationPreviewView = z.infer<
  typeof LineIdentityRevocationPreviewViewSchema
>;
export type LineIdentityReplacementPreviewView = z.infer<
  typeof LineIdentityReplacementPreviewViewSchema
>;
export type LineIdentityRevocationApplyRequest = z.infer<
  typeof LineIdentityRevocationApplyRequestSchema
>;
export type LineIdentityReplacementApplyRequest = z.infer<
  typeof LineIdentityReplacementApplyRequestSchema
>;
export type LineIdentityRevocationActionRequest = z.infer<
  typeof LineIdentityRevocationActionRequestSchema
>;
export type LineIdentityRevocationRequestView = z.infer<
  typeof LineIdentityRevocationRequestViewSchema
>;
export type LineIdentityBindingListQuery = z.infer<
  typeof LineIdentityBindingListQuerySchema
>;
export type LineIdentityBindingSort = z.infer<
  typeof LineIdentityBindingSortSchema
>;
export type LineIdentityRoleCounts = z.infer<
  typeof LineIdentityRoleCountsSchema
>;
export type LineIdentityReviewType = z.infer<
  typeof LineIdentityReviewTypeSchema
>;
export type LineIdentityReviewStatus = z.infer<
  typeof LineIdentityReviewStatusSchema
>;
export type LineIdentityReviewDecision = z.infer<
  typeof LineIdentityReviewDecisionSchema
>;
export type LineIdentityReviewView = z.infer<
  typeof LineIdentityReviewViewSchema
>;
export type LineIdentityReviewPageView = z.infer<
  typeof LineIdentityReviewPageViewSchema
>;
export type LineIdentityReviewApplyView = z.infer<
  typeof LineIdentityReviewApplyViewSchema
>;
export type LineIdentityReviewSummaryView = z.infer<
  typeof LineIdentityReviewSummaryViewSchema
>;
export type LineIdentityReviewListQuery = z.infer<
  typeof LineIdentityReviewListQuerySchema
>;
export type LineIdentityReviewPreviewRequest = z.infer<
  typeof LineIdentityReviewPreviewRequestSchema
>;
export type LineIdentityReviewPreviewView = z.infer<
  typeof LineIdentityReviewPreviewViewSchema
>;
export type LineIdentityReviewApplyRequest = z.infer<
  typeof LineIdentityReviewApplyRequestSchema
>;

export const UnboundOrderCandidateSchema = z
  .object({
    case_no: z.string(),
    client_id: z.number().int(),
    client_name: z.string(),
    client_phone: z.string(),
    start_date: z.string().nullable().optional(),
    status: z.string(),
  })
  .strict();

export const UnboundProvisionalCandidateSchema = z
  .object({
    registration_id: z.number().int(),
    name: z.string(),
    phone: z.string(),
    line_user_id: z.string(),
    client_id: z.number().int().nullable().optional(),
    submitted_at: z.string().nullable().optional(),
    version: z.number().int().nonnegative().optional(),
  })
  .strict();

export const UnboundPairingCandidatesViewSchema = z
  .object({
    orders: z.array(UnboundOrderCandidateSchema),
    provisional_registrations: z.array(UnboundProvisionalCandidateSchema),
  })
  .strict();

export const PairProvisionalRegistrationRequestSchema = z
  .object({
    provisional_registration_id: z.number().int().positive(),
    target_case_no: z.string().min(1).max(50),
    reason: z.string().max(1000),
    idempotency_key: z.string().min(1).max(191),
    correlation_id: z.string().min(1).max(191),
  })
  .strict();

export const PairProvisionalRegistrationResultViewSchema = z
  .object({
    case_no: z.string(),
    client_id: z.number().int(),
    client_name: z.string(),
    line_user_id: z.string(),
    status: z.string(),
  })
  .strict();

export type UnboundOrderCandidate = z.infer<typeof UnboundOrderCandidateSchema>;
export type UnboundProvisionalCandidate = z.infer<typeof UnboundProvisionalCandidateSchema>;
export type UnboundPairingCandidatesView = z.infer<typeof UnboundPairingCandidatesViewSchema>;
export type PairProvisionalRegistrationRequest = z.infer<typeof PairProvisionalRegistrationRequestSchema>;
export type PairProvisionalRegistrationResultView = z.infer<typeof PairProvisionalRegistrationResultViewSchema>;

export const LineIdentityCandidateQuerySchema = z.object({subject_type: LineBindingSubjectTypeSchema, search: z.string().max(191).optional(), page: z.number().int().min(1).optional(), page_size: z.number().int().min(1).max(100).optional()}).strict();
export const LineIdentityCandidateSchema = z.object({subject_type: LineBindingSubjectTypeSchema, subject_reference: z.string(), subject_name: z.string(), subject_display_reference: z.string().nullable().optional(), current_line_user_id: z.string().nullable().optional()}).strict();
export const LineIdentityCandidatePageSchema = z.object({items:z.array(LineIdentityCandidateSchema),total:z.number().int().nonnegative(),page:z.number().int().positive(),page_size:z.number().int().positive().max(100)}).strict();
export type LineIdentityCandidateQuery = z.infer<typeof LineIdentityCandidateQuerySchema>;
export type LineIdentityCandidate = z.infer<typeof LineIdentityCandidateSchema>;
export type LineIdentityCandidatePage = z.infer<typeof LineIdentityCandidatePageSchema>;
