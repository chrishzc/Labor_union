/**
 * File: weekly_operations_report_schemas.ts
 * Description: 定義營運週報三分頁、期間、彙總與資料品質問題的 strict canonical view。
 */
import { z } from 'zod';
import { SubsidyReportRowSchema } from './subsidy_report_query_schemas';

export const WEEKLY_REPORT_SCHEMA_VERSION = 'operations-report.v5' as const;

const DateSchema = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
const NonNegativeNullableIntegerSchema = z.number().int().nonnegative().nullable();

export const WeeklyOperationsReportPeriodSchema = z.strictObject({
  start_date: DateSchema,
  end_date: DateSchema,
  timezone: z.literal('Asia/Taipei'),
  period_label: z.string().min(1),
});

export const WeeklyOperationsReportSummarySchema = z.strictObject({
  application_count: z.number().int().nonnegative(),
  general_eligible_count: z.number().int().nonnegative(),
  general_ineligible_count: NonNegativeNullableIntegerSchema,
  subsidized_eligible_count: z.number().int().nonnegative(),
  subsidized_ineligible_count: NonNegativeNullableIntegerSchema,
  indigenous_eligible_count: z.number().int().nonnegative(),
  indigenous_ineligible_count: NonNegativeNullableIntegerSchema,
  rejection_unpartitioned_count: z.number().int().nonnegative(),
  order_established_count: z.number().int().nonnegative(),
  negotiating_count: z.number().int().nonnegative(),
  cancelled_count: z.number().int().nonnegative(),
  incomplete_count: z.number().int().nonnegative(),
});

export const WeeklyReportCaseTotalsSchema = z.strictObject({
  ...WeeklyOperationsReportSummarySchema.shape,
  year: z.number().int().positive(),
  month: z.number().int().min(1).max(12).nullable(),
  start_date: DateSchema,
  end_date: DateSchema,
  promotion_count: NonNegativeNullableIntegerSchema,
  inquiry_count: NonNegativeNullableIntegerSchema,
  review_rejected_count: z.number().int().nonnegative(),
  order_status_counts: z.record(z.string().min(1), z.number().int().nonnegative()),
});

export const WeeklyOperationsCaseRowSchema = z.strictObject({
  serial_number: z.number().int(),
  month_label: z.string(),
  application_date_roc: z.string(),
  general_eligible: z.number().int().min(0).max(1),
  general_ineligible: z.number().int().min(0).max(1),
  subsidized_eligible: z.number().int().min(0).max(1),
  subsidized_ineligible: z.number().int().min(0).max(1),
  indigenous_eligible: z.number().int().min(0).max(1),
  indigenous_ineligible: z.number().int().min(0).max(1),
  order_established: z.number().int().min(0).max(1),
  negotiating: z.number().int().min(0).max(1),
  cancelled: z.number().int().min(0).max(1),
  review_rejected: z.number().int().min(0).max(1),
  service_status: z.string(),
  notes: z.string(),
  case_no: z.string().min(1),
  applicant_name: z.string().min(1),
  application_date: DateSchema.nullable(),
  identity_status: z.string().nullable(),
  review_result: z.enum(['general_eligible', 'subsidized_eligible', 'indigenous_eligible', 'rejected_unpartitioned', 'pending']),
  order_status: z.string().nullable(),
  service_days: z.number().int().nonnegative().nullable(),
  service_hours_per_day: z.number().nonnegative().nullable(),
  planned_start_date: DateSchema.nullable(),
  planned_end_date: DateSchema.nullable(),
  district: z.string().nullable(),
  data_quality_codes: z.array(z.string()),
  week_start_date: DateSchema.nullable(),
  week_end_date: DateSchema.nullable(),
  week_label: z.string(),
});

export const WeeklyOperationsServiceRowSchema = z.strictObject({
  assignment_id: z.number().int().positive(),
  case_no: z.string().min(1),
  client_name: z.string().min(1),
  staff_name: z.string().min(1),
  staff_union_no: z.string().max(50).nullable().optional(),
  service_start_date: DateSchema.nullable(),
  service_end_date: DateSchema.nullable(),
  period_start_date: DateSchema,
  period_end_date: DateSchema,
  service_hours_per_day: z.number().positive().nullable(),
  weekly_work_days: z.number().int().nonnegative(),
  weekly_hours: z.number().positive().nullable(),
  order_status: z.string().min(1),
  completed: z.boolean(),
  data_quality_codes: z.array(z.string()),
});

export const WeeklyOperationsDataQualityIssueSchema = z.strictObject({
  code: z.string().min(1),
  field: z.string().min(1),
  row_count: z.number().int().nonnegative(),
  message: z.string().min(1),
});

const ZeroDecimalTextSchema = z.string().regex(/^0+(?:\.0+)?$/);
const EstablishedUnservedSubsidyStatus = '成立後未服務';

export const WeeklyOperationsSubsidyRowSchema = z.strictObject({
  ...SubsidyReportRowSchema.shape,
  subsidy_hours: z.union([SubsidyReportRowSchema.shape.subsidy_hours, ZeroDecimalTextSchema]),
  subsidy_days: z.union([SubsidyReportRowSchema.shape.subsidy_days, ZeroDecimalTextSchema]),
  service_days: z.number().int().nonnegative(),
  application_roc_year: z.number().int().positive().nullable(),
  claim_period_label: z.string(),
  reconciliation_status: z.string(),
  notes: z.string(),
  district: z.string().nullable().optional(),
  assigned_staff_names: z.array(z.string()).optional(),
}).refine((row) => {
  const volume = [Number(row.subsidy_hours), Number(row.subsidy_days), row.service_days];
  const isZeroService = row.service_days === 0 || row.reconciliation_status === EstablishedUnservedSubsidyStatus;
  if (isZeroService) {
    return (row.reconciliation_status === '' || row.reconciliation_status === '結案' || row.reconciliation_status === EstablishedUnservedSubsidyStatus)
      && [...volume, row.subsidy_amount_ntd, row.unit_price_ntd].every((value) => value === 0);
  }
  return volume.every((value) => value > 0);
}, '補助時數、補助天數與服務天數必須符合報表狀態');

export const WeeklyOperationsSubsidyPartitionSchema = z.strictObject({
  citizen_kind: z.enum(['general', 'subsidized', 'indigenous']),
  row_count: z.number().int().nonnegative(),
  total_amount_ntd: z.number().int().nonnegative(),
  rows: z.array(WeeklyOperationsSubsidyRowSchema),
});

export const WeeklyReportMetricSchema = z.strictObject({
  week_start_date: DateSchema,
  week_end_date: DateSchema,
  promotion_count: NonNegativeNullableIntegerSchema,
  inquiry_count: NonNegativeNullableIntegerSchema,
  updated_at: z.string().datetime({ offset: true }).nullable(),
});

export const WeeklyOperationsReportSchema = z.strictObject({
  schema_version: z.literal('operations-report.v4'),
  period: WeeklyOperationsReportPeriodSchema,
  generated_at: z.string().datetime({ offset: true }),
  source_revision: z.string().min(1),
  summary: WeeklyOperationsReportSummarySchema,
  case_rows: z.array(WeeklyOperationsCaseRowSchema),
  subsidy_partitions: z.array(WeeklyOperationsSubsidyPartitionSchema).length(3),
  service_rows: z.array(WeeklyOperationsServiceRowSchema),
  weekly_metrics: z.array(WeeklyReportMetricSchema),
  annual_totals: z.array(WeeklyReportCaseTotalsSchema),
  monthly_subtotals: z.array(WeeklyReportCaseTotalsSchema),
  data_quality_issues: z.array(WeeklyOperationsDataQualityIssueSchema),
});

export const WeeklyOperationsReportV3Schema = WeeklyOperationsReportSchema.omit({
  annual_totals: true,
  monthly_subtotals: true,
}).extend({ schema_version: z.literal('operations-report.v3') });

export const WeeklyOperationsReportV5Schema = WeeklyOperationsReportSchema.extend({
  schema_version: z.literal(WEEKLY_REPORT_SCHEMA_VERSION),
  case_rows: z.array(WeeklyOperationsCaseRowSchema.extend({ cancel_reason: z.string().nullable() })),
});

export const WeeklyOperationsReportResponseSchema = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  data: z.discriminatedUnion('schema_version', [
    WeeklyOperationsReportV3Schema,
    WeeklyOperationsReportSchema,
    WeeklyOperationsReportV5Schema,
  ]),
  error: z.string().nullable().optional(),
});

export type WeeklyOperationsReport = z.infer<typeof WeeklyOperationsReportSchema>;
export type WeeklyOperationsReportData = z.infer<typeof WeeklyOperationsReportResponseSchema>['data'];

const CaseStatisticsSummarySchema = z.strictObject({
  order_established_count: z.number().int().nonnegative(),
  negotiating_count: z.number().int().nonnegative(),
  cancelled_count: z.number().int().nonnegative(),
  review_rejected_count: z.number().int().nonnegative(),
  application_count: z.number().int().nonnegative(),
  general_eligible_count: z.number().int().nonnegative(),
  general_ineligible_count: z.number().int().nonnegative().nullable(),
  subsidized_eligible_count: z.number().int().nonnegative(),
  subsidized_ineligible_count: z.number().int().nonnegative().nullable(),
  indigenous_eligible_count: z.number().int().nonnegative(),
  indigenous_ineligible_count: z.number().int().nonnegative().nullable(),
  order_status_counts: z.strictObject({
    '待補件': z.number().int().nonnegative(), '洽談中': z.number().int().nonnegative(),
    '訂單成立': z.number().int().nonnegative(), '服務中': z.number().int().nonnegative(),
    '訂單完成': z.number().int().nonnegative(), '訂單取消': z.number().int().nonnegative(),
  }),
  unclassified_qualification_count: z.number().int().nonnegative(),
  other_status_count: z.number().int().nonnegative(),
});

export const CaseStatisticsResponseSchema = z.strictObject({
  success: z.literal(true), message: z.string(), error: z.string().nullable(),
  data: z.strictObject({
    case_category: z.enum(['subsidy', 'non_citizen']),
    year: z.number().int().min(1).max(9998),
    quarter: z.number().int().min(1).max(4).nullable(),
    month: z.number().int().min(1).max(12).nullable(),
    start_date: DateSchema, end_date: DateSchema, timezone: z.literal('Asia/Taipei'),
    available_years: z.array(z.number().int().min(1).max(9998)),
    annual_application_count: z.number().int().nonnegative(),
    summary: CaseStatisticsSummarySchema, generated_at: z.string(),
  }),
});
export type CaseStatisticsData = z.infer<typeof CaseStatisticsResponseSchema>['data'];
