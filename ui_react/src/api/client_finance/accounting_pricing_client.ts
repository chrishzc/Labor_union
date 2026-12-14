import { z } from 'zod';
import { notifyCaseAccountingChanged } from '../shared/case_accounting_changes';
import { sessionClient } from '../auth/session_client';
import { decodePayload } from '../shared/runtime_decoder';
import { transport } from '../shared/transport';
import { ApiHttpError } from '../shared/typed_errors';
import { FullSubsidyCashSettlementSchema } from './full_subsidy_cash_settlement';

const money = z.number().int().positive();
const rates = z.strictObject({ covered: z.number().int().nonnegative(), excess: money });
export const PricingTermsSchema = z.strictObject({ identity_name: z.string().min(1).max(100),
  rule: z.enum(['citizen', 'social', 'non_citizen']), subsidy_hours: z.number().nonnegative().multipleOf(0.5),
  daily_subsidy_hours: z.number().min(0).max(24).multipleOf(0.5).nullish(),
  client: rates, payroll: rates });
const depositDays = z.number().int().min(0).max(2147483647).nullable().optional();
const policyIdentity = PricingTermsSchema.extend({ deposit_service_days: depositDays });
export const PricingPolicySchema = z.strictObject({ effective_on: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
  identities: z.array(policyIdentity).min(1), twins_client: rates, twins_payroll: rates,
  indigenous_deposit_service_days: depositDays });
const version = z.strictObject({ revision: z.number().int().positive(), policy: PricingPolicySchema, actor: z.string(), reason: z.string() });
const catalog = z.strictObject({ revision: z.number().int().nonnegative(), versions: z.array(version) });
const amount = z.number().int().nonnegative();
const impact = z.strictObject({ covered_hours: z.number().nonnegative().nullable(), excess_hours: z.number().nonnegative().nullable(),
  case_total_amount: amount.nullable(), union_income_amount: z.number().int().nullable(),
  client_amount: amount.nullable(), staff_covered_amount: amount.nullable(), staff_excess_amount: amount.nullable(), staff_total_amount: amount.nullable(),
  subsidy_amount: amount.nullable(), subsidy_return_amount: amount.nullable() });
const historicalAmountUpdate = z.strictObject({ identity: z.string(), computed: amount, effective: amount,
  before_computed: amount, before_effective: amount, mode: z.enum(['automatic', 'manual']) });
const historicalPersonPricing = z.strictObject({ assignment_identity: z.string(), staff_id: z.number().int().positive(),
  staff_name: z.string(), hours: z.number().nonnegative().nullable(), before_amount: amount.nullable(),
  after_amount: amount.nullable(), delta: z.number().int().nullable(),
  snapshot_hourly_rate: amount.nullable().optional(), effective_hourly_rate: amount.nullable().optional(),
  calculated_amount: amount.nullable().optional() });
export const HistoricalRepricingPlanSchema = z.strictObject({
  client_updates: z.array(historicalAmountUpdate), staff_updates: z.array(historicalAmountUpdate),
  persons: z.array(historicalPersonPricing),
  pending: z.array(z.string()), client_exempt: z.boolean(), client_delta: z.number().int().nullable(), subsidy_delta: z.number().int().nullable(),
  full_subsidy_cash_settlement: FullSubsidyCashSettlementSchema.nullish(),
});
const caseView = z.strictObject({ case_no: z.string(), revision: z.number().int().nonnegative(),
  source: z.enum(['legacy', 'policy', 'manual']), terms: PricingTermsSchema, impact,
  historical: z.boolean().optional(), accounting_pending: z.array(z.string()).optional(),
  historical_payroll: z.array(historicalPersonPricing).optional() });
const preview = z.strictObject({ current: caseView, candidate: PricingTermsSchema, before: impact, after: impact,
  preview_fingerprint: z.string().regex(/^[0-9a-f]{64}$/), historical_plan: HistoricalRepricingPlanSchema.nullable().optional(),
  full_subsidy_cash_settlement: FullSubsidyCashSettlementSchema.nullish() });
const receipt = z.strictObject({ revision: z.number().int().positive(), accounting_pending: z.array(z.string()).optional() });
export type PricingTerms = z.infer<typeof PricingTermsSchema>;
export type PricingPolicyIdentity = z.infer<typeof policyIdentity>;
export type PricingPolicy = z.infer<typeof PricingPolicySchema>;
export type PricingCatalog = z.infer<typeof catalog>;
export type CasePricing = z.infer<typeof caseView>;
export type PricingPreview = z.infer<typeof preview>;
export type PricingImpact = z.infer<typeof impact>;
export type HistoricalRepricingPlan = z.infer<typeof HistoricalRepricingPlanSchema>;

export function pricingIdentityLabel(terms: PricingTerms): string {
  if (['原民', '原住民市民'].includes(terms.identity_name)) return '原住民';
  if (!['一般市民', '補助市民', '社福', '低收入戶', '中低收入戶', '非市民'].includes(terms.identity_name)) return terms.identity_name;
  return { citizen: '一般市民', social: '補助市民', non_citizen: '非市民' }[terms.rule];
}

export function defaultDailySubsidyHours(identityName: string, rule: PricingTerms['rule']): number {
  if (rule === 'non_citizen') return 0;
  if (rule === 'social' || ['補助市民', '社福', '低收入戶', '中低收入戶', '原住民', '原民', '原住民市民'].includes(identityName)) return 8;
  return 4;
}

/** Copy a stored policy into a new draft; amounts and historical versions stay intact. */
export function pricingPolicyDraft(policy: PricingPolicy): PricingPolicy {
  const { indigenous_deposit_service_days, ...draft } = structuredClone(policy);
  const identities = draft.identities.map(item => {
    const label = pricingIdentityLabel(item);
    return {
      ...item, identity_name: label,
      daily_subsidy_hours: item.daily_subsidy_hours ?? defaultDailySubsidyHours(label, item.rule),
      deposit_service_days: policyDepositDays(policy, item),
    };
  });
  if (!identities.some(item => item.identity_name === '原住民')) {
    identities.push({
      identity_name: '原住民', rule: 'citizen', subsidy_hours: 80, daily_subsidy_hours: 8,
      client: { covered: 350, excess: 300 }, payroll: { covered: 350, excess: 300 },
      deposit_service_days: indigenous_deposit_service_days ?? null,
    });
  }
  return { ...draft, identities };
}

export function policyDepositDays(policy: PricingPolicy, item: PricingPolicyIdentity): number | null {
  return item.deposit_service_days ?? (pricingIdentityLabel(item) === '原住民' ? policy.indigenous_deposit_service_days : null) ?? null;
}

export function pricingTermsError(terms: PricingTerms): string {
  if (terms.rule === 'non_citizen' && (terms.subsidy_hours !== 0 || (terms.daily_subsidy_hours ?? 0) !== 0 || terms.client.covered !== 0 || terms.payroll.covered !== 0)) return '非市民的補助時數、每日補助上限與補助內時薪必須為 0。';
  if (terms.client.covered !== terms.payroll.covered) return '補助範圍內的客戶時薪與月嫂時薪必須相等，才能向政府報帳。';
  if (terms.subsidy_hours > 0 && terms.client.covered <= 0) return '有補助時數時，補助內時薪必須為正整數。';
  return '';
}

function pricingErrorLabel(code: string): string | undefined {
  switch (code) {
    case 'case_pricing_stale':
    case 'pricing_write_conflict': return '計價資料已變更，請重新查詢後再儲存。';
    case 'case_pricing_identity_not_confirmed': return '本案補助身分待確認，請至客戶資料核對。';
    case 'case_pricing_identity_rule_immutable': return '計價調整只能沿用本案補助身分。若須更正身分，請至客戶資料辦理。';
    case 'case_pricing_birth_source_ambiguous': return '本案胎數資料不一致，請至客戶資料核對正式胎數。';
    case 'case_pricing_service_facts_required': return '本案缺少可計價的服務資料，請先核對服務條件與已確認服務日期或歷史服務時數。';
    case 'case_pricing_payroll_snapshot_required': return '本案缺少月嫂給付資料，請先核對案件的月嫂與薪資資料。';
    case 'payroll_rate_policy_not_found': return '本案指派缺少可用的月嫂薪資費率快照或對應費率政策，請核對指派費率與計價政策。';
    case 'payroll_bootstrap_required': return '本案尚未建立正式月嫂薪資帳務，請先核對帳務初始化狀態。';
    case 'payroll_case_policy_bootstrap_required': return '本案尚未綁定正式月嫂薪資費率政策，請核對案件費率來源。';
    case 'payroll_case_account_missing': return '找不到本案的正式月嫂薪資帳務，請至案件帳務核對。';
    case 'payroll_scheduling_aggregate_missing': return '本案缺少正式排班資料，請先核對已確認的排班。';
    case 'payroll_effective_generation_missing': return '本案沒有生效的排班版本，請核對目前有效的班表。';
    case 'payroll_rate_snapshot_mismatch': return '本案月嫂費率快照與正式指派不一致，請核對指派與費率來源。';
    case 'case_pricing_rate_authority_invalid': return '本案計價費率來源無法確認，請核對已綁定的費率政策或人工計價紀錄。';
    case 'historical_client_payment_terms_missing': return '本案缺少歷史客戶付款條件，請核對原期款與正式付款資料。';
    case 'order_terms_start_date_required': return '本案缺少服務開始日，請先核對正式服務條件。';
    case 'order_terms_service_days_required': return '本案缺少可確認的服務天數，請先核對正式服務條件。';
    case 'pricing_schema_not_initialized': return '計價資料尚未初始化，請聯絡系統管理員。';
    case 'pricing_storage_unavailable': return '計價資料暫時無法讀取，請稍後重試。';
    case 'client_finance_bootstrap_required': return '本案尚未建立正式帳務資料，請先核對帳務初始化狀態。';
    case 'case_pricing_override_missing': return '找不到本案綁定的人工計價設定，請核對既有帳務資料。';
    case 'case_pricing_bound_policy_missing': return '找不到本案綁定的計價政策版本，請核對案件及政策版本。';
    case 'case_pricing_settled_subsidy_correction_required': return '本次調整涉及已核銷的補助，請先核對原補助紀錄與更正方式。';
    case 'full_subsidy_existing_financial_history_conflict': return '本案已有收付款或退款紀錄，無法自動改為免自備，請先核對原始帳務。';
    case 'client_refund_recipient_snapshot_missing': return '本案調整將產生退款，但缺少客戶退款銀行帳戶；請先至客戶資料補齊退款帳號後再儲存。';
    case 'historical_pricing_unique_assignment_required': return '本案的歷史月嫂無法唯一確認，請核對原始派案。';
    case 'historical_pricing_original_installments_required': return '本案缺少原始期款，請先核對歷史收款資料。';
    case 'historical_pricing_original_payable_required': return '本案缺少原始月嫂應付，請先核對歷史薪資資料。';
    case 'historical_pricing_original_subsidy_return_required': return '本案缺少原始補助退款，請先核對歷史退款資料。';
    case 'historical_pricing_amount_conflict': return '本次計價差額無法套用至原始金額，請核對歷史收付款與退款資料。';
    case 'pricing_covered_rates_must_match': return '補助範圍內的客戶時薪與月嫂時薪必須相等，才能向政府報帳。';
    case 'pricing_covered_rate_must_be_positive': return '有補助時數時，補助內時薪必須為正整數。';
    default: return undefined;
  }
}

export function pricingRequestError(error: ApiHttpError, fallback: string): string {
  return pricingErrorLabel(error.code) ?? (error.status === 403 ? '目前帳號無權執行個案計價調整。' : fallback);
}

export function casePricingReadError(error: unknown): string {
  const fallback = '目前無法取得本案計價資料，請重新查詢。';
  if (!(error instanceof ApiHttpError)) return fallback;
  if (error.status === 401) return '登入已失效，請重新登入後查詢計價資料。';
  if (error.status === 403) return '目前帳號無權查閱本案計價資料。';
  return pricingRequestError(error, fallback);
}

export function historicalPendingLabel(code: string): string {
  const labels: Readonly<Record<string, string>> = {
    historical_pricing_original_installments_required: '缺少可唯一辨識的原客戶期款，客戶端差額待核對。',
    historical_pricing_original_installments_ambiguous: '原客戶期款歸屬不明，客戶端差額待核對。',
    historical_pricing_client_amount_unresolved: '客戶差額與原期款不相容，請核對原帳。',
    historical_pricing_original_payable_required: '缺少可唯一辨識的原月嫂應付，該人差額待核對。',
    historical_pricing_original_subsidy_return_required: '原補助退款歸屬待核對。',
    historical_pricing_original_subsidy_return_ambiguous: '原補助退款有多筆來源，請核對款項歸屬。',
    historical_pricing_subsidy_amount_unresolved: '補助差額與原退款不相容，請核對原帳。',
    historical_pricing_person_service_hours_required: '此指派缺少可確認的個人服務時數，該人差額待核對。',
    historical_pricing_payroll_amount_unresolved: '此指派的薪資差額與原應付不相容，請核對原帳。',
    historical_pricing_assignments_required: '缺少可確認的歷史指派，月嫂差額待核對。',
    historical_pricing_birth_bound_policy_required: '缺少本案綁定的正式胎數費率，請核對原計價來源。',
    historical_pricing_standard_twins_difference_pending: '已確認雙胞胎有效時薪。請預覽並確認尚未入帳的月嫂應付差額。',
    historical_pricing_total_service_hours_required: '整案服務時數尚未確認，客戶與補助差額待核對。',
    historical_pricing_original_calculation_basis_required: '更正前服務量尚未確認，無法判定歷史差額；請先核對原計算基準。',
    historical_terms_deposit_pending: '樓層費差額尚未入帳，請在案件帳務核對原訂金。',
    client_finance_bootstrap_required: '本案缺少正式客戶帳務，請在案件帳務核對原期款。',
    payroll_bootstrap_required: '本案缺少正式月嫂帳務，請在月嫂帳務核對原應付。',
    historical_completed_service_volume_unresolved: '此指派的歷史服務量尚未確認，請補齊各人服務證據。',
    historical_pricing_service_attribution_required: '各人服務量尚未確認，請先核對歷史服務歸屬。',
    case_pricing_settled_subsidy_correction_required: '補助已有核銷，差額須沿原補助更正流程核對。',
    historical_pricing_amount_conflict: '差額與原款項金額不相容，請核對原帳。',
  };
  const [reason, ...source] = code.split(':');
  return `${labels[reason ?? ''] ?? pricingErrorLabel(reason ?? '') ?? '原帳或服務量證據不足，請至同案歷史帳務查核。'}${source.length ? ` 來源 ${source.join(':')}` : ''}`;
}

function options(key?: string) {
  const token = sessionClient.getToken();
  if (!token) throw new Error('請先登入。');
  const headers: Record<string, string> = key ? { 'Idempotency-Key': key } : {};
  return { token, headers };
}
function decode<T>(schema: z.ZodType<T>, value: unknown): T {
  return decodePayload(z.strictObject({ success: z.literal(true), message: z.string(), data: schema, error: z.string().nullable().optional() }), value).data;
}
const root = '/api/v1/accounting-pricing';
const adjustmentFingerprint = z.string().regex(/^[0-9a-f]{64}$/);
const adjustmentRow = {
  obligation_identity: z.string().min(1),
  before_ntd: amount,
  after_ntd: amount,
  paid_ntd: amount,
  remaining_before_ntd: amount.nullable(),
  remaining_after_ntd: amount.nullable(),
};
export const UnsettledClientAdjustmentRowSchema = z.strictObject({
  ...adjustmentRow,
  payment_stage: z.string().min(1),
  action: z.enum(['unchanged', 'adjust_unpaid', 'protected']).optional(),
});
const adjustmentAmounts = {
  client_rows: z.array(UnsettledClientAdjustmentRowSchema),
  payroll_rows: z.array(z.strictObject({
    ...adjustmentRow,
    staff_id: z.number().int().positive(),
    after_ntd: amount.nullable(),
    assignment_id: z.number().int().positive().nullable().optional(),
    service_days: z.number().nonnegative().nullable().optional(),
    service_hours: z.number().nonnegative().nullable().optional(),
    delta_ntd: z.number().int().nullable().optional(),
    action: z.enum(['unchanged', 'adjust_unpaid', 'create_missing', 'protected']).optional(),
  })),

  reason_code: z.string().nullable(),
  client_before_ntd: amount.nullable(),
  client_after_ntd: amount.nullable(),
  payroll_before_ntd: amount.nullable(),
  payroll_after_ntd: amount.nullable(),
  client_paid_ntd: amount.nullable(),
  payroll_paid_ntd: amount.nullable(),
};
const unsettledAdjustment = z.discriminatedUnion('status', [
  z.strictObject({ ...adjustmentAmounts, status: z.literal('ready'), preview_fingerprint: adjustmentFingerprint }),
  z.strictObject({ ...adjustmentAmounts, status: z.enum(['blocked', 'not_needed']), preview_fingerprint: z.null() }),
]);
export type UnsettledAdjustment = z.infer<typeof unsettledAdjustment>;
const adjustmentPath = (caseNo: string) => `${root}/cases/${encodeURIComponent(caseNo)}/unsettled-adjustment`;
export const accountingPricingClient = {
  async catalog() { return decode(catalog, await transport.get(root, options())); },
  async savePolicy(policy: PricingPolicy, expectedRevision: number, reason: string, key: string) {
    return decode(receipt, await transport.post(`${root}/policies`, { policy: PricingPolicySchema.parse(policy), expected_revision: expectedRevision, reason }, options(key)));
  },
  async unsettledAdjustment(caseNo: string, signal?: AbortSignal) {
    return decode(unsettledAdjustment, await transport.get(adjustmentPath(caseNo), { ...options(), signal }));
  },
  async applyUnsettledAdjustment(caseNo: string, previewFingerprint: string, reason: string, key: string) {
    const result = decode(unsettledAdjustment, await transport.post(`${adjustmentPath(caseNo)}/apply`, {
      preview_fingerprint: adjustmentFingerprint.parse(previewFingerprint), reason,
    }, options(key)));
    notifyCaseAccountingChanged(caseNo);
    return result;
  },
  async queryCase(caseNo: string) { return decode(caseView, await transport.get(`${root}/cases/${encodeURIComponent(caseNo)}`, options())); },
  async previewCase(caseNo: string, terms: PricingTerms, expectedRevision: number) {
    return decode(preview, await transport.post(`${root}/cases/${encodeURIComponent(caseNo)}/preview`,
      { terms: PricingTermsSchema.parse(terms), expected_revision: expectedRevision }, options()));
  },
  async applyCase(caseNo: string, terms: PricingTerms, expectedRevision: number, reason: string, key: string, previewFingerprint?: string) {
    const result = decode(receipt, await transport.post(`${root}/cases/${encodeURIComponent(caseNo)}/apply`,
      { terms: PricingTermsSchema.parse(terms), expected_revision: expectedRevision, reason,
        ...(previewFingerprint ? { preview_fingerprint: previewFingerprint } : {}) }, options(key)));
    notifyCaseAccountingChanged(caseNo);
    return result;
  },
};

export { catalog as PricingCatalogSchema, caseView as CasePricingSchema, preview as CasePricingPreviewSchema, receipt as PricingReceiptSchema };
