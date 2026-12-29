import { ImportFieldIssueSchema } from '../case_import/import_field_issues';
import { z } from 'zod';
import { HistoricalRepricingPlanSchema } from '../client_finance/accounting_pricing_client';
import { MatchingPlanSyncSchema } from '../orders/matching_plan_sync_schemas';
import { OrderTermsSchema } from '../orders/order_query_schemas';

const nullableText = z.string().nullable();
const optionalNullableText = z.string().nullish().transform((value) => value ?? null);
const optionalNullablePositiveInt = z.number().int().positive().nullish().transform((value) => value ?? null);
const optionalNullableBoolean = z.boolean().nullish().transform((value) => value ?? null);
const profileValues = z.strictObject({
  identity_status: nullableText.optional(), admin_notes: nullableText.optional(),
  email: nullableText.optional(),
  service_type: nullableText.optional(),
  due_month: nullableText.optional(), reject_reason: nullableText.optional(),
  name: nullableText, gender: nullableText, phone: nullableText, city: nullableText,
  district: nullableText.optional(), address: nullableText, residence_type: nullableText, delivery_type: nullableText,
  baby_info: nullableText, notes: nullableText,
});
const beclassValues = z.strictObject({
  requires_cooking: z.boolean().nullable().optional(),
  id_number: nullableText.optional(),
  holiday_double_pay: z.enum(['是', '否']).nullish(),
  ingredient_purchase: z.enum(['需月嫂代購(實報實銷)', '自行準備']).nullish(),
  refund_account_status: z.enum(['complete', 'incomplete']).nullable().optional(),
  birth_date: nullableText.optional(), refund_bank_code: nullableText.optional(), refund_account_no: nullableText.optional(),
  name: nullableText, email: nullableText, phone: nullableText, tel: nullableText,
  ext: nullableText, city: nullableText, zip_code: nullableText, address: nullableText,
  admin_notes: nullableText, multi_birth_count: nullableText, birth_order: nullableText.optional(),
});
const orderInformationValue = z.union([z.string(), z.boolean(), z.number()]).nullable();
const orderInformationValues = z.strictObject({
  dietary_habits: orderInformationValue,
  vegetarian_preference: orderInformationValue,
  alcohol_ratio: orderInformationValue,
  cooking_oil_type: orderInformationValue,
  maternal_allergy: orderInformationValue,
  special_care_notes: orderInformationValue,
  meal_preferences: orderInformationValue,
  cooking_tools: orderInformationValue,
  bath_water_prep: orderInformationValue,
  breastfeeding_method: orderInformationValue,
  multi_birth_count: orderInformationValue,
  stair_floor_fee_mode: orderInformationValue,
  parking_space_provided: orderInformationValue,
  other_babies_present: orderInformationValue,
});
const financeValues = z.strictObject({
  virtual_account: z.string().min(1).nullable(), service_unit_price_ntd: z.number().int().positive(),
  service_hours: z.number().nonnegative(), customer_payable_total_ntd: z.number().int().nonnegative(),
  deposit_amount_ntd: z.number().int().nonnegative(), first_payment_amount_ntd: z.number().int().nonnegative(),
  second_payment_amount_ntd: z.number().int().nonnegative(), received_total_ntd: z.number().int().nonnegative(),
  customer_balance_ntd: z.number().int(), subsidy_return_amount_ntd: z.number().int().nonnegative().nullable(), subsidy_amount_ntd: z.number().int().nonnegative().nullable().optional(),
  subsidy_return_due_date: nullableText, subsidy_return_status: nullableText,
});
const fieldCapabilities = z.record(z.string(), z.strictObject({
  owner: z.enum(['client_profile', 'client_beclass', 'order_terms']),
  editable: z.boolean(), reason: nullableText, options: z.array(z.string()).nullable(),
}));

const accountingDate = z.string().regex(/^\d{4}-\d{2}-\d{2}$/).nullable();
const clientObligationDate = z.strictObject({
  obligation_identity: z.string().min(1),
  obligation_type: z.enum(['deposit', 'first', 'second', 'subsidy_return']),
  due_date: accountingDate,
});
const staffObligationDate = z.strictObject({
  obligation_identity: z.string().min(1), obligation_kind: z.string().min(1),
  due_date: accountingDate, staff_id: z.number().int().positive(), staff_name: nullableText,
});

export const ClientRegistrySummarySchema = z.strictObject({
  identity_status: nullableText.optional(),
  client_id: z.number().int().positive(), case_no: z.string().min(1),
  imported_virtual_accounts: z.array(z.string().min(1)), built_in_virtual_account: z.string().nullable(),
  effective_virtual_account: z.string().nullable().optional(), name: nullableText,
  phone: nullableText, city: nullableText, district: z.string().nullable().optional(), multi_birth_count: optionalNullableText, service_days: optionalNullablePositiveInt,
  requires_cooking: optionalNullableBoolean, planned_start_date: nullableText, order_status: nullableText,
  service_type: nullableText.optional(),
  staff_payment_due_date: accountingDate.optional(),
  estimated_self_funded_staff_due_date: accountingDate.optional(),
  estimated_subsidy_payment_date: accountingDate.optional(),
  client_obligation_dates: z.array(clientObligationDate).optional(),
  staff_obligation_dates: z.array(staffObligationDate).optional(),
  claim_application_year: z.number().int().min(1).max(9999).nullable().optional(),
  claim_application_month: z.number().int().min(1).max(12).nullable().optional(),
  birth_date: nullableText.optional(),
  refund_bank_code: nullableText.optional(),
  refund_account_no: nullableText.optional(),
});
export const ClientRegistryPageSchema = z.strictObject({
  items: z.array(ClientRegistrySummarySchema), next_cursor: z.string().nullable(),
  next_offset: z.number().int().positive().nullable().optional(),
});
export const ClientRegistryFilterOptionsSchema = z.strictObject({
  values: z.array(z.string().nullable()), next_offset: z.number().int().positive().nullable(),
});
export const ApprovedPendingCaseCitizenSchema = z.strictObject({
  client_id: z.number().int().positive(),
  registration_id: z.number().int().positive().nullable(),
  name: nullableText,
  phone: nullableText,
  identity_status: nullableText,
  created_at: nullableText,
  approved_at: nullableText,
  has_questionnaire: z.boolean(),
  line_bound: z.boolean(),
});
export const ApprovedPendingCaseCitizensPageSchema = z.strictObject({
  items: z.array(ApprovedPendingCaseCitizenSchema),
  total: z.number().int().nonnegative(),
  next_offset: z.number().int().positive().nullable(),
});
export type ClientRegistryFilterField = 'case_no' | 'name' | 'identity_status' | 'phone' | 'district' | 'multi_birth_count' | 'order_status' | 'service_type' | 'requires_cooking' | 'service_days' | 'planned_start_date' | 'deposit_due_date' | 'first_due_date' | 'second_due_date' | 'subsidy_return_due_date' | 'staff_payment_due_date';
export type ClientRegistryFilterOperator = 'in' | 'not_in' | 'contains' | 'starts_with' | 'equals' | 'gt' | 'lt' | 'between' | 'blank';
export interface ClientRegistryColumnFilter { field: ClientRegistryFilterField; operator: ClientRegistryFilterOperator; values: (string | null)[] }
export type ClientRegistryFilterOptions = z.infer<typeof ClientRegistryFilterOptionsSchema>;
export const ClientRegistryChangeHistoryItemSchema = z.strictObject({
  sequence: z.number().int().positive(),
  event_type: z.string().min(1),
  label: z.string().min(1),
  reason: z.string().max(500),
  actor: z.string().min(1),
  occurred_at: z.string().datetime({ offset: true }),
});
export const ClientRegistryChangeHistorySchema = z.array(ClientRegistryChangeHistoryItemSchema);
export const ClientRegistryDetailSchema = z.strictObject({
  import_field_issues: z.array(ImportFieldIssueSchema).default([]),
  order_dates: z.strictObject({planned_start_date: nullableText, planned_end_date: nullableText, actual_start_date: nullableText, actual_end_date: nullableText}).nullable().optional(),
  case_no: z.string().min(1),
  service_type: nullableText.optional(),
  client: z.strictObject({ client_id: z.number().int().positive(), version: z.number().int().nonnegative(), values: profileValues, field_capabilities: fieldCapabilities }),
  beclass: z.strictObject({
    status: z.enum(['ready', 'unbound', 'duplicate_binding']), record_id: z.number().int().positive().nullable(),
    source_kind: z.enum(['imported', 'admin_manual']).nullable(),
    full_refund_account_visible: z.boolean().optional(),
    birth_count_correction_mode: z.enum(['standard', 'locked', 'historical_service_completed']).optional(),
    version: z.number().int().nonnegative().nullable(), values: beclassValues.nullable(), field_capabilities: fieldCapabilities,
  }),
  order_information: z.strictObject({
    status: z.enum(['ready', 'unbound', 'duplicate_binding']),
    values: orderInformationValues.nullable(),
    field_issues: z.record(z.string(), z.string()),
  }),
  finance: z.strictObject({ status: z.enum(['ready', 'not_ready']), code: nullableText, values: financeValues.nullable() }),
  order_terms: z.strictObject({ status: z.enum(['ready', 'not_found', 'not_ready']), code: nullableText, data: OrderTermsSchema.nullable(), field_capabilities: fieldCapabilities }),
});
const IdentityPricingAmountsSchema = z.strictObject({
  client_amount: z.number().int().nullable(),
  staff_total_amount: z.number().int().nullable(),
  subsidy_amount: z.number().int().nullable(),
});
export const RegistryMutationPreviewSchema = z.strictObject({
  owner: z.enum(['client_profile', 'client_beclass']), aggregate_identity: z.string(),
  current_version: z.number().int().nonnegative(), before: z.record(z.string(), orderInformationValue), after: z.record(z.string(), orderInformationValue),
  preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/),
  historical_impact: HistoricalRepricingPlanSchema.nullable().optional(),
  identity_pricing_impact: z.strictObject({ before: IdentityPricingAmountsSchema, after: IdentityPricingAmountsSchema }).nullable().optional(),
  candidate_recontact_required: z.boolean().optional(),
});
export const RegistryMutationReceiptSchema = z.strictObject({
  owner: z.enum(['client_profile', 'client_beclass']), aggregate_identity: z.string(),
  resulting_version: z.number().int().positive(), changed_fields: z.array(z.string()),
  preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/), idempotency_key: z.string(), replayed: z.boolean(),
  readback: z.record(z.string(), orderInformationValue),
  accounting_pending: z.array(z.string()).optional(),
  matching_plan_synces: z.array(MatchingPlanSyncSchema.extend({case_no:z.string().min(1)})).optional(),
});
const response = <T extends z.ZodTypeAny>(data: T) => z.strictObject({ success: z.boolean(), message: z.string(), data: data.nullable(), error: z.string().nullable() });
export const ClientRegistryPageResponseSchema = response(ClientRegistryPageSchema);
export const ClientRegistryFilterOptionsResponseSchema = response(ClientRegistryFilterOptionsSchema);
export const ApprovedPendingCaseCitizensPageResponseSchema = response(ApprovedPendingCaseCitizensPageSchema);
export const ClientRegistryDetailResponseSchema = response(ClientRegistryDetailSchema);
export const ClientRegistryChangeHistoryResponseSchema = response(ClientRegistryChangeHistorySchema);
export const RegistryMutationPreviewResponseSchema = response(RegistryMutationPreviewSchema);
export const RegistryMutationReceiptResponseSchema = response(RegistryMutationReceiptSchema);

export type ClientRegistryPage = z.infer<typeof ClientRegistryPageSchema>;
export type ApprovedPendingCaseCitizen = z.infer<typeof ApprovedPendingCaseCitizenSchema>;
export type ApprovedPendingCaseCitizensPage = z.infer<typeof ApprovedPendingCaseCitizensPageSchema>;
export type ClientRegistrySortBy = 'case_no' | 'customer_name' | 'service_days' | 'expected_start_date';
export type ClientRegistrySortOrder = 'asc' | 'desc';
export type ClientRegistryDetail = z.infer<typeof ClientRegistryDetailSchema>;
export type ClientRegistryChangeHistoryItem = z.infer<typeof ClientRegistryChangeHistoryItemSchema>;
export type RegistryMutationPreview = z.infer<typeof RegistryMutationPreviewSchema>;
export type RegistryMutationReceipt = z.infer<typeof RegistryMutationReceiptSchema>;
export type ClientProfileChanges = Partial<Omit<z.infer<typeof profileValues>, 'baby_info'>>;
export type BeClassChanges = Partial<Omit<z.infer<typeof beclassValues>, 'refund_account_status'> & z.infer<typeof orderInformationValues>>;
