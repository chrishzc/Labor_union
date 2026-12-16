import { z, type ZodType } from 'zod';
import {
  PreviewSchema as OrderServiceCompletionPreviewSchema,
  ReceiptSchema as OrderServiceCompletionReceiptSchema,
} from '../../api/orders/order_service_completion_client';
import {
  AddCandidatesResultSchema,
  CandidateContactPoolSchema,
  CandidateWillingnessResultSchema,
  CaseInformationPreviewSchema,
  CaseWeeklyServicePreviewSchema,
  InformationPackagePreviewSchema,
  InformationPreviewSchema,
  ManualInformationPreviewSchema,
  ManualInformationReceiptSchema,
  SendCandidateInformationResultSchema,
  WeeklyServicePreviewSchema,
} from '../../api/scheduling/candidate_contact_pool_client';
import {
  HistorySchema as CommuteHistorySchema,
  RouteSchema as CommuteRouteSchema,
  UsageSchema as CommuteUsageSchema,
} from '../../api/scheduling/commute_client';
import { SchedulingEligibilityCollisionProjectionSchema } from '../../api/scheduling/eligibility_collision_schemas';
import {
  HolidayAccountingReceiptSchema,
  HolidayCalendarSchema,
  HolidayPreviewSchema,
  HolidayReceiptSchema,
  HolidayRowSchema,
} from '../../api/scheduling/holiday_schemas';
import {
  LeaveSubstitutionAssignmentsSchema,
  LeaveSubstitutionPreviewSchema,
  LeaveSubstitutionReceiptSchema,
} from '../../api/scheduling/leave_substitution_schemas';
import {
  MatchingScheduleManualPreviewSchema,
  MatchingScheduleStateSchema,
} from '../../api/scheduling/matching_schedule_confirmation_client';
import { SchedulePrecisionResultSchema } from '../../api/scheduling/schedule_precision_client';
import { SchedulingCurrentProjectionSchema } from '../../api/scheduling/scheduling_current_schemas';
import {
  arrangementSchema as AutomaticArrangementStatusSchema,
  completionSchema as AutomaticCompletionStatusSchema,
  CompletionDateSyncReceiptSchema,
} from '../../api/scheduling/service_arrangement_status_client';
import {
  handoverContextSchema,
  optionsSchema as ServiceStartStaffOptionsSchema,
  serviceStartPageSchema,
  serviceStartViewSchema,
} from '../../api/scheduling/service_start_client';
import { StaffAssignmentOptionsSchema } from '../../api/scheduling/staff_assignment_options_client';
import { StaffMonthlyScheduleSchema } from '../../api/scheduling/staff_monthly_schedule_client';
import { SubstitutionPayablesLineageSchema } from '../../api/scheduling/substitution_payables_lineage_client';
import {
  PreviewSchema as WaitingDepositAcquirePreviewSchema,
  ReceiptSchema as WaitingDepositAcquireReceiptSchema,
  ReleasePreviewSchema as WaitingDepositReleasePreviewSchema,
  ReleaseReceiptSchema as WaitingDepositReleaseReceiptSchema,
} from '../../api/scheduling/waiting_deposit_lock_client';

const HolidayQueryDataSchema = z.union([HolidayCalendarSchema, z.array(HolidayRowSchema)]);
const HolidayAccountingReceiptListSchema = z.array(HolidayAccountingReceiptSchema);
const RetiredAssignmentRestDatesSchema = z.strictObject({
  code: z.literal('legacy_leave_schedule_writer_retired'),
  message: z.string(),
  replacement: z.string(),
});

function response(
  method: 'get' | 'post' | 'put',
  path: string,
  schemaName: string,
  schema: ZodType,
) {
  return { method, path, status: '200', schemaName, schema, envelope: 'data' } as const;
}

export const schedulingContractBindings = [
  response(
    'get',
    '/api/v1/scheduling/eligibility-collisions',
    'SchedulingEligibilityCollisionProjectionSchema',
    SchedulingEligibilityCollisionProjectionSchema,
  ),
  response(
    'get',
    '/api/v1/scheduling/staff/{staff_id}/current-calendar',
    'SchedulingCurrentProjectionSchema',
    SchedulingCurrentProjectionSchema,
  ),
  response('get', '/api/v1/staff/{staff_id}/monthly-schedule', 'StaffMonthlyScheduleSchema', StaffMonthlyScheduleSchema),
  response(
    'get',
    '/api/v1/staff/{staff_id}/assignment-schedules',
    'StaffAssignmentOptionsSchema',
    StaffAssignmentOptionsSchema,
  ),
  response('get', '/api/v1/holidays', 'HolidayQueryDataSchema', HolidayQueryDataSchema),
  response(
    'get',
    '/api/v1/holidays/accounting-results',
    'HolidayAccountingReceiptListSchema',
    HolidayAccountingReceiptListSchema,
  ),
  response('post', '/api/v1/holidays/preview', 'HolidayPreviewSchema', HolidayPreviewSchema),
  response('post', '/api/v1/holidays/apply', 'HolidayReceiptSchema', HolidayReceiptSchema),
  response(
    'get',
    '/api/v1/orders/{case_no}/leave-substitution/assignments',
    'LeaveSubstitutionAssignmentsSchema',
    LeaveSubstitutionAssignmentsSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/leave-substitution/preview',
    'LeaveSubstitutionPreviewSchema',
    LeaveSubstitutionPreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/leave-substitution/apply',
    'LeaveSubstitutionReceiptSchema',
    LeaveSubstitutionReceiptSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/leave-substitution/{batch_key}/payables-lineage',
    'SubstitutionPayablesLineageSchema',
    SubstitutionPayablesLineageSchema,
  ),
  response('get', '/api/v1/scheduling/commute-usage', 'CommuteUsageSchema', CommuteUsageSchema),
  response('post', '/api/v1/scheduling/commute-usage/reconciliation', 'CommuteUsageSchema', CommuteUsageSchema),
  response('get', '/api/v1/orders/{case_no}/commute-history', 'CommuteHistorySchema', CommuteHistorySchema),
  response('post', '/api/v1/orders/{case_no}/caregivers/{staff_id}/commute', 'CommuteRouteSchema', CommuteRouteSchema),
  response('post', '/api/v1/orders/calculate-schedule', 'SchedulePrecisionResultSchema', SchedulePrecisionResultSchema),
  response(
    'get',
    '/api/v1/orders/{case_no}/candidate-contact-pool',
    'CandidateContactPoolSchema',
    CandidateContactPoolSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates',
    'AddCandidatesResultSchema',
    AddCandidatesResultSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/candidate-contact-pool/information/preview',
    'CaseInformationPreviewSchema',
    CaseInformationPreviewSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/candidate-contact-pool/weekly-service/preview',
    'CaseWeeklyServicePreviewSchema',
    CaseWeeklyServicePreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/candidate-contact-pool/weekly-service/preview',
    'CaseWeeklyServicePreviewSchema',
    CaseWeeklyServicePreviewSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates/{candidate_id}/information/preview',
    'InformationPreviewSchema',
    InformationPreviewSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates/{candidate_id}/information/package/preview',
    'InformationPackagePreviewSchema',
    InformationPackagePreviewSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates/{candidate_id}/weekly-service/preview',
    'WeeklyServicePreviewSchema',
    WeeklyServicePreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates/{candidate_id}/weekly-service/preview',
    'WeeklyServicePreviewSchema',
    WeeklyServicePreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates/{candidate_id}/information',
    'SendCandidateInformationResultSchema',
    SendCandidateInformationResultSchema,
  ),
  response(
    'put',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates/{candidate_id}/willingness',
    'CandidateWillingnessResultSchema',
    CandidateWillingnessResultSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates/{candidate_id}/information/manual-confirmation/preview',
    'ManualInformationPreviewSchema',
    ManualInformationPreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/candidate-contact-pool/candidates/{candidate_id}/information/manual-confirmation',
    'ManualInformationReceiptSchema',
    ManualInformationReceiptSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/waiting-deposit-lock/acquire/preview',
    'WaitingDepositAcquirePreviewSchema',
    WaitingDepositAcquirePreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/waiting-deposit-lock/acquire/apply',
    'WaitingDepositAcquireReceiptSchema',
    WaitingDepositAcquireReceiptSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/waiting-deposit-locks/{lock_id}/release/preview',
    'WaitingDepositReleasePreviewSchema',
    WaitingDepositReleasePreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/waiting-deposit-locks/{lock_id}/release/apply',
    'WaitingDepositReleaseReceiptSchema',
    WaitingDepositReleaseReceiptSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/automatic-arrangement',
    'AutomaticArrangementStatusSchema',
    AutomaticArrangementStatusSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/service-completion',
    'AutomaticCompletionStatusSchema',
    AutomaticCompletionStatusSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/service-completion/sync-date',
    'CompletionDateSyncReceiptSchema',
    CompletionDateSyncReceiptSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/service-completion/preview',
    'OrderServiceCompletionPreviewSchema',
    OrderServiceCompletionPreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/service-completion/apply',
    'OrderServiceCompletionReceiptSchema',
    OrderServiceCompletionReceiptSchema,
  ),
  response('get', '/api/v1/scheduling/service-start/todos', 'serviceStartPageSchema', serviceStartPageSchema),
  response(
    'get',
    '/api/v1/scheduling/service-start/staff-options',
    'ServiceStartStaffOptionsSchema',
    ServiceStartStaffOptionsSchema,
  ),
  response(
    'get',
    '/api/v1/scheduling/service-start/handover/context',
    'handoverContextSchema',
    handoverContextSchema,
  ),
  response(
    'post',
    '/api/v1/scheduling/service-start/handover/inquire',
    'serviceStartViewSchema',
    serviceStartViewSchema,
  ),
  response(
    'get',
    '/api/v1/scheduling/service-start/{request_id}',
    'serviceStartViewSchema',
    serviceStartViewSchema,
  ),
  response(
    'post',
    '/api/v1/scheduling/service-start/{request_id}/inquire',
    'serviceStartViewSchema',
    serviceStartViewSchema,
  ),
  response(
    'post',
    '/api/v1/scheduling/service-start/{request_id}/invite',
    'serviceStartViewSchema',
    serviceStartViewSchema,
  ),
  response(
    'post',
    '/api/v1/scheduling/service-start/{request_id}/dates',
    'serviceStartViewSchema',
    serviceStartViewSchema,
  ),
  response(
    'post',
    '/api/v1/scheduling/service-start/{request_id}/defer',
    'serviceStartViewSchema',
    serviceStartViewSchema,
  ),
  response(
    'get',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/schedule-confirmation',
    'MatchingScheduleStateSchema',
    MatchingScheduleStateSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/schedule-confirmation/send',
    'MatchingScheduleStateSchema',
    MatchingScheduleStateSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/schedule-confirmation/manual-preview',
    'MatchingScheduleManualPreviewSchema',
    MatchingScheduleManualPreviewSchema,
  ),
  response(
    'post',
    '/api/v1/orders/{case_no}/matching-plans/{plan_id}/schedule-confirmation/manual-apply',
    'MatchingScheduleStateSchema',
    MatchingScheduleStateSchema,
  ),
  response(
    'put',
    '/api/v1/orders/schedule-confirmation/recipients/{recipient_id}',
    'MatchingScheduleStateSchema',
    MatchingScheduleStateSchema,
  ),
  response(
    'post',
    '/api/v1/assignment-schedules/{assignment_id}/rest-dates/leave-resolution/batch-preview',
    'RetiredAssignmentRestDatesSchema',
    RetiredAssignmentRestDatesSchema,
  ),
  response(
    'post',
    '/api/v1/assignment-schedules/{assignment_id}/rest-dates/leave-resolution/batch-apply',
    'RetiredAssignmentRestDatesSchema',
    RetiredAssignmentRestDatesSchema,
  ),
  response(
    'put',
    '/api/v1/assignment-schedules/{assignment_id}/rest-dates',
    'RetiredAssignmentRestDatesSchema',
    RetiredAssignmentRestDatesSchema,
  ),
  response(
    'post',
    '/api/v1/assignment-schedules/{assignment_id}/rest-dates/leave-resolution/preview',
    'RetiredAssignmentRestDatesSchema',
    RetiredAssignmentRestDatesSchema,
  ),
  response(
    'post',
    '/api/v1/assignment-schedules/{assignment_id}/rest-dates/leave-resolution/apply',
    'RetiredAssignmentRestDatesSchema',
    RetiredAssignmentRestDatesSchema,
  ),
] as const;
