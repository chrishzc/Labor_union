/**
 * File: accounts_payable_query_schemas.ts
 * Description: 定義Accounts Payable server-canonical preview的嚴格Zod契約。
 */
import { z } from 'zod';
const DateSchema = z.iso.date();
const nonnegative = z.number().int().nonnegative();
const UnselectedSubsidyCaseSchema = z.strictObject({
  case_no: z.string(), client_name: z.string(), identity_status: z.string(), full_subsidy: z.boolean(),
  case_total_ntd: nonnegative, client_paid_ntd: nonnegative, client_unpaid_ntd: nonnegative, subsidy_ntd: nonnegative,
  staff_names: z.array(z.string()), plan_version: nonnegative,
});
export type UnselectedSubsidyCase = z.infer<typeof UnselectedSubsidyCaseSchema>;
const PreflightSchema = z.strictObject({
  needs_refresh_count: nonnegative, refresh_breakdown: z.string(),
  blocked_settlement_cases: z.array(z.strictObject({ case_no: z.string(), reason: z.string() })),
  unselected_scheme_cases: z.array(UnselectedSubsidyCaseSchema),
});
export const AccountsPayablePreviewSchema = z.strictObject({
  target_payment_date: DateSchema,
  preflight: PreflightSchema,
  row_count: z.number().int().nonnegative(),
  total_amount_ntd: z.number().int().nonnegative(),
  rows: z.array(z.strictObject({
    payment_date: DateSchema,
    payment_type: z.enum(['staff_payable', 'client_refund', 'client_subsidy_return']),
    recipient_name: z.string(),
    bank_code: z.string(),
    bank_account: z.string(),
    amount_ntd: z.number().int().positive(),
    obligation_identities: z.array(z.string()),
    case_numbers: z.array(z.string()),
    recipient_identity_card: z.string(),
  })),
});
export const AccountsPayableResponseSchema = z.strictObject({ success: z.boolean(), message: z.string(), data: AccountsPayablePreviewSchema, error: z.string().nullable().optional() });
export const CaseStaffPayableAuditSchema = z.strictObject({
  case_no: z.string().min(1),
  target_payment_date: DateSchema,
  items: z.array(z.strictObject({
    case_no: z.string().min(1),
    staff_id: z.number().int().positive().nullable(),
    recipient_name: z.string().min(1).nullable(),
    obligation_identity: z.string().min(1).nullable(),
    amount_due_ntd: z.number().int().nonnegative().nullable(),
    balance_ntd: z.number().int().nonnegative().nullable(),
    order_due_date: DateSchema.nullable(),
    effective_due_date: DateSchema.nullable(),
    source: z.enum(['formal_obligation', 'historical_projection', 'order_facts']),
    disposition: z.enum(['selected_month', 'other_month', 'date_not_formed', 'missing_calculation_basis', 'paid_or_settled', 'blocked']),
    reason: z.string().min(1),
  })),
});
export const CaseStaffPayableAuditResponseSchema = z.strictObject({ success: z.boolean(), message: z.string(), data: CaseStaffPayableAuditSchema, error: z.string().nullable().optional() });
const HistoricalPayableAuditItemSchema = CaseStaffPayableAuditSchema.shape.items.element.extend({
  current_event_id: z.number().int().positive().nullable(),
});
export const HistoricalPayableLookupResponseSchema = CaseStaffPayableAuditResponseSchema.extend({
  data: z.array(HistoricalPayableAuditItemSchema),
});
export type HistoricalPayableAuditItem = z.infer<typeof HistoricalPayableAuditItemSchema>;
export type AccountsPayablePreview = z.infer<typeof AccountsPayablePreviewSchema>;
export type CaseStaffPayableAudit = z.infer<typeof CaseStaffPayableAuditSchema>;
