import type { ZodType } from 'zod';
import {
  LineIdentityBindingPageViewSchema,
  LineIdentityBindingViewSchema,
  LineIdentityCandidatePageSchema,
  LineIdentityReplacementPreviewViewSchema,
  LineIdentityReviewPageViewSchema,
  LineIdentityReviewPreviewViewSchema,
  LineIdentityReviewSummaryViewSchema,
  LineIdentityReviewViewSchema,
  LineIdentityRevocationPreviewViewSchema,
  LineIdentityRevocationRequestViewSchema,
  PairProvisionalRegistrationResultViewSchema,
  UnboundPairingCandidatesViewSchema,
} from '../../api/line_identity/line_identity_schemas';
import { StaffLiffPreviewContextSchema } from '../../api/line_staff_liff_preview/staff_liff_preview_schemas';

function response(
  method: 'get' | 'post',
  path: string,
  schemaName: string,
  schema: ZodType,
) {
  return { method, path, status: '200', schemaName, schema, envelope: 'data' } as const;
}

export const lineIdentityContractBindings = [
  response(
    'get',
    '/api/v1/line/identity-bindings',
    'LineIdentityBindingPageViewSchema',
    LineIdentityBindingPageViewSchema,
  ),
  response(
    'get',
    '/api/v1/line/identity-bindings/replacement-candidates',
    'LineIdentityCandidatePageSchema',
    LineIdentityCandidatePageSchema,
  ),
  response(
    'get',
    '/api/v1/line/identity-bindings/unbound-candidates',
    'UnboundPairingCandidatesViewSchema',
    UnboundPairingCandidatesViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity-bindings/pair-provisional',
    'PairProvisionalRegistrationResultViewSchema',
    PairProvisionalRegistrationResultViewSchema,
  ),
  response(
    'get',
    '/api/v1/line/identity-bindings/{line_user_id}',
    'LineIdentityBindingViewSchema',
    LineIdentityBindingViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity-bindings/{line_user_id}/replacement/preview',
    'LineIdentityReplacementPreviewViewSchema',
    LineIdentityReplacementPreviewViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity-bindings/{line_user_id}/replacement/apply',
    'LineIdentityBindingViewSchema',
    LineIdentityBindingViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity-bindings/{line_user_id}/menu/resync',
    'LineIdentityBindingViewSchema',
    LineIdentityBindingViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity-bindings/{line_user_id}/revocation/preview',
    'LineIdentityRevocationPreviewViewSchema',
    LineIdentityRevocationPreviewViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity-bindings/{line_user_id}/revocation/apply',
    'LineIdentityRevocationRequestViewSchema',
    LineIdentityRevocationRequestViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity-bindings/revocations/{request_id}/retry',
    'LineIdentityRevocationRequestViewSchema',
    LineIdentityRevocationRequestViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity-bindings/revocations/{request_id}/manual-complete',
    'LineIdentityRevocationRequestViewSchema',
    LineIdentityRevocationRequestViewSchema,
  ),
  response(
    'get',
    '/api/v1/line/identity/reviews/numbered',
    'LineIdentityReviewPageViewSchema',
    LineIdentityReviewPageViewSchema,
  ),
  response(
    'get',
    '/api/v1/line/identity/reviews/summary',
    'LineIdentityReviewSummaryViewSchema',
    LineIdentityReviewSummaryViewSchema,
  ),
  response(
    'get',
    '/api/v1/line/identity/reviews/{request_id}',
    'LineIdentityReviewViewSchema',
    LineIdentityReviewViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity/reviews/{request_id}/{decision}/preview',
    'LineIdentityReviewPreviewViewSchema',
    LineIdentityReviewPreviewViewSchema,
  ),
  response(
    'post',
    '/api/v1/line/identity/reviews/{request_id}/{decision}/apply',
    'LineIdentityReviewViewSchema',
    LineIdentityReviewViewSchema,
  ),
  response(
    'get',
    '/api/v1/line/admin/staff-liff-preview/{staff_id}/context',
    'StaffLiffPreviewContextSchema',
    StaffLiffPreviewContextSchema,
  ),
] as const;
