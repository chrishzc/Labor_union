/** Typed archive commands and case facts; never infer settlement in the browser. */
import { z } from 'zod';
import { exactNtd } from '../shared/exact_ntd';
import { OrderSummaryItemSchema } from '../orders/order_query_schemas';
import { StaffFundingPortionSchema } from '../staff_payables/staff_payables_query_schemas';
import { historicalMarkerSchema } from './monthly_accounting_client';
import { transport } from '../shared/transport';
import { sessionClient } from '../auth/session_client';
import { ApiDecodeError, ApiHttpError } from '../shared/typed_errors';
import { decodePayload } from '../shared/runtime_decoder';

const money = z.number().int();
const arrangementSchema=z.strictObject({case_no:z.string(),version:z.number().int().nonnegative(),events:z.array(z.strictObject({version:z.number().int().positive(),action:z.enum(['confirm_direct','withdraw_direct']),reason:z.string(),actor:z.string(),created_at:z.string().datetime({offset:true})}))});
export type CaseArrangement=z.infer<typeof arrangementSchema>;
export type ArrangementCommand={action:'confirm_direct'|'withdraw_direct';reason:string;expected_version:number};
function verifyArrangement(data:CaseArrangement,caseNo:string){
 if(data.case_no!==caseNo||data.version!==data.events.length||data.events.some((event,i)=>event.version!==i+1))throw new ApiDecodeError('案件安排或歷史版本不一致。');
 return data;
}
const subsidyPlanSchema=z.strictObject({case_no:z.string(),version:z.number().int().nonnegative(),events:z.array(z.strictObject({version:z.number().int().positive(),scheme:z.enum(['split','advance','direct']),actor:z.string(),created_at:z.string().datetime({offset:true}),source:z.enum(['manual','bank','receipt']).optional(),bank_row_identity:z.string().nullable().optional(),receipt_identity:z.string().nullable().optional()}))});
export type CaseSubsidyPlan=z.infer<typeof subsidyPlanSchema>;
export type SubsidyPlanCommand={scheme:'split'|'advance'|'direct';expected_version:number;preview_fingerprint?:string};
const subsidyPlanPreviewSchema=z.strictObject({case_no:z.string(),scheme:z.enum(['split','advance','direct']),plan_version:z.number().int().nonnegative(),subsidy_ntd:exactNtd.nullable(),total_ntd:exactNtd.nullable(),confirmation_only:z.boolean(),payables:z.array(z.strictObject({identity:z.string(),recipient:z.string(),amount_ntd:exactNtd,due_date:z.string().nullable()})),blocker:z.string().nullable(),preview_fingerprint:z.string().regex(/^[0-9a-f]{64}$/),manual_adjustment_reminder:z.string().nullable().optional(),original_unpaid_refund_ntd:exactNtd.nullable().optional()});
export type SubsidyPlanPreview=z.infer<typeof subsidyPlanPreviewSchema>;
function verifyPlan(plan:CaseSubsidyPlan,caseNo:string){if(plan.case_no!==caseNo||plan.version!==plan.events.length||plan.events.some((row,index)=>row.version!==index+1))throw new ApiDecodeError('人工方案來源或版本不一致。');return plan;}
const item = z.strictObject({ staff_id:z.number().int().nullish(), staff_union_no:z.string().nullish(), collection_expected_ntd: exactNtd.nullable().optional(), collection_remaining_ntd: exactNtd.nullable().optional(), service_days: z.number().int().nullable().optional(), funding_portions: z.array(StaffFundingPortionSchema).optional(), identity: z.string(), direction: z.enum(['receivable', 'payable']), label: z.string(), party: z.string(), expected_ntd: money, actual_ntd: money, has_payment: z.boolean(), version: z.string(), due_date: z.string().nullable(), summary_included: z.boolean().optional(), unallocated_surplus_ntd: money.optional(), remaining_ntd: money.nullable().optional(), noncash_ntd: money.optional(), root_settled_ntd: money.optional(), settled: z.boolean().optional(), recognized_ntd: money.optional(), payment_stage: z.enum(['deposit','first','second']).nullable().optional() });
const warning = z.strictObject({ item_identity: z.string(), kind: z.enum(['over_received', 'over_paid', 'under_paid']), expected_ntd: money, actual_ntd: money, difference_ntd: money, source_version: z.string(), dismissed: z.boolean(), dismissed_by: z.string().nullable(), dismissed_at: z.string().nullable() });
const bankMemoSchema=z.strictObject({identity:z.string(),occurred_on:z.string().nullable(),memo:z.string()});
export type CaseBankMemo=z.infer<typeof bankMemoSchema>;
const collectionProgressSchema = z.strictObject({
  stage: z.enum(['deposit', 'first', 'second', 'scheme', 'settled']),
  sources_complete: z.boolean(),
  no_subsidy_required: z.boolean().optional(),
  customer_subsidy_cleared: z.boolean().optional(),
  expected_ntd: exactNtd.nullable(),
  received_ntd: exactNtd.nullable(),
  remaining_ntd: exactNtd.nullable(),
  due_date: z.string().nullable(),
});
const detail = z.strictObject({ bank_memos:z.array(bankMemoSchema).optional(), case_no: z.string(), client_name: z.string(), receivable_ntd: money.nullable(), received_ntd: money.nullable(), payable_ntd: money.nullable(), paid_ntd: money.nullable(), pending_warning_count: z.number().int().nonnegative(), client_items: z.array(item), staff_items: z.array(item), transactions: z.array(z.strictObject({ identity: z.string(), item_identity: z.string(), occurred_on: z.string(), kind: z.string(), amount_ntd: money, bank: z.string().nullable(), bank_amount_ntd: money.nullish(), transfer_fee_ntd: money.nullish(), funding_kind: z.enum(['client', 'subsidy']).nullable().optional(), combined_payout: z.boolean().optional(), payout_event_identity: z.string().nullable().optional() })), warnings: z.array(warning), remaining_in_ntd: money.nullable().optional(), remaining_out_ntd: money.nullable().optional(), staff_receivable_ntd:money.nullable().optional(),customer_amount_ntd:money.nullable().optional(),net_customer_amount_ntd:money.nullable().optional(),customer_fully_received:z.boolean().nullable().optional(),subsidy_ntd:money.nullable().optional(),scheme:z.enum(['unknown','waiting','split','advance','direct']).optional(),cash_by_flow:z.strictObject({C:money,G:money,PS:money,PT:money,RS:money,RT:money}).nullable().optional(),cash_net_ntd:money.nullable().optional(),customer_burden_ntd:money.nullable().optional(),arrangement:arrangementSchema.nullable().optional(),scheme_conflict:z.boolean().optional(),unallocated_service_difference_ntd:money.nullable().optional(),can_confirm_direct:z.boolean().optional(), collection_progress:collectionProgressSchema.nullable().optional(), subsidy_plan:subsidyPlanSchema.nullable().optional(),ongoing_completed:z.boolean().optional(), bank_facts: z.array(z.strictObject({ identity: z.string(), occurred_on: z.string(), direction: z.enum(['in', 'out']), amount_ntd: money.positive(), cases: z.array(z.string()), bank: z.string().nullable().optional(), cash_flow: z.enum(['C','G','PS','PT','RS','RT']).nullable().optional() })).optional(), historical_marker: historicalMarkerSchema.nullable().optional() });
const caseDetail = detail.extend({
  accounting_action_hints: z.strictObject({
    subsidy_refund_pending: z.boolean(),
    subsidy_installments_pending: z.boolean(),
    subsidy_installments_missing: z.boolean(),
    subsidy_confirmation_evidence_changed: z.boolean(),
    subsidy_reconfirmation_required: z.boolean(),
    unpaid_subsidy_refund_ntd: exactNtd.nullable(),
    payroll_review_required: z.boolean(),
  }).nullish(),
  ongoing_blocking_reasons: z.array(z.string()).optional(),
  customer_collection_and_plan_complete: z.boolean().optional(),
  case_total_ntd: exactNtd.nullable().optional(),
  client_net_payable_ntd: exactNtd.nullable().optional(),
  scheme_pending_reason: z.string().nullable().optional(),
  scheme_evidence_identities: z.array(z.string()).optional(),
  zero_stages: z.array(z.enum(["deposit", "first", "second"])).optional(),
  full_subsidy: z.boolean().optional(),
  historical_stages: z.boolean().optional(),
  accounting_close_eligible: z.boolean().optional(),
  full_subsidy_eligibility: z.boolean().nullable().optional(),
  accounting_pending_reasons: z.array(z.string()).optional(),
  stale_payment_evidence_identities: z.array(z.string()).optional(),
  pending_bank_row_identities: z.array(z.string()).optional(),
  subsidy_pending_reason: z.string().nullable().optional(),
  staff_accounting_availability: z.array(z.strictObject({
    staff_union_no: z.string().nullish(), assignment_id: z.number().int().nullable(), staff_id: z.number().int().nullable(), party: z.string(),
    obligation_identities: z.array(z.string()), status: z.enum(['formal','not_established','needs_review']),
    pending_reasons: z.array(z.string()), estimated_self_pay_date: z.string().nullable(), estimated_subsidy_date: z.string().nullable(),
    recorded_due_date: z.string().nullable().optional(),
    estimated_amount_ntd: exactNtd.nullable().optional(),
    service_days: z.number().int().nullable().optional(),
  })).optional(),
  estimated_subsidy_payment_date: z.string().nullable().optional(),
  subsidy_payments: z.array(z.strictObject({
    staff_id:z.number().int().nullish(), staff_union_no:z.string().nullish(), recipient: z.enum(['staff', 'client']), party: z.string(), amount_ntd: exactNtd,
    due_date: z.string().nullable(), source: z.enum(['estimate', 'formal']),
  })).optional(),
  manual_supplement_receipt: z.strictObject({case_no:z.string(),row_id:money.positive(),entry_id:money.positive(),direction:z.string(),target_item:z.string(),amount_ntd:exactNtd,reconciled:z.boolean()}).nullable().optional(),
  receivable_ntd: exactNtd.nullable(), received_ntd: exactNtd.nullable(),
  payable_ntd: exactNtd.nullable(), paid_ntd: exactNtd.nullable(),
  remaining_in_ntd: exactNtd.nullable().optional(), remaining_out_ntd: exactNtd.nullable().optional(),
  client_items: z.array(item.extend({
    subsidy_covered_ntd: exactNtd.refine(value => value >= 0, '補助抵充不得為負數。').optional(),
    obligation_type: z.string().nullable().optional(),
    source_event_identity: z.string().nullable().optional(),
    payment_evidence: z.enum(['historical_paid', 'historical_settled']).nullable().optional(),
    payment_date: z.string().nullable().optional(),
    expected_ntd: exactNtd, actual_ntd: exactNtd, remaining_ntd: exactNtd.nullable().optional(),
    noncash_ntd: exactNtd.optional(), root_settled_ntd: exactNtd.optional(), recognized_ntd: exactNtd.optional(), unallocated_surplus_ntd: exactNtd.optional(),
  })),
  cancellation_settlement: z.strictObject({
    processed_on: z.string(), service_due_ntd: exactNtd, fee_ntd: exactNtd, net_received_ntd: exactNtd,
    fee_received_ntd: exactNtd, refund_due_ntd: exactNtd, additional_charge_due_ntd: exactNtd,
    obligation_identity: z.string().nullable(),
    bank_refunded_ntd: exactNtd.nullable().optional(),
    transfer_fee_ntd: exactNtd.nullable().optional(),
    service_remaining_ntd: exactNtd.optional(),
    fee_remaining_ntd: exactNtd.optional(),
  }).nullable().optional(),
});
const receipt = z.strictObject({ identity: z.string().nullable(), saved_count: money, excluded_count: money });
const envelope = <T extends z.ZodTypeAny>(data: T) => z.strictObject({ success: z.literal(true), message: z.string(), data, error: z.string().nullable().optional() });
export const financeCaseListSchema = z.strictObject({
  items: z.array(z.strictObject({
    order: OrderSummaryItemSchema,
    accounting: z.strictObject({
      case_total_ntd: exactNtd.nullable(),
      collection_progress: collectionProgressSchema.nullable(),
      ongoing_completed: z.boolean(),
      ongoing_blocking_reasons: z.array(z.string()).optional(),
      customer_collection_and_plan_complete: z.boolean().optional(),
      accounting_pending_reasons: z.array(z.string()).default([]),
      scheme_pending_reason: z.string().nullable().default(null),
      has_formal_obligations: z.boolean().default(false),
      historical_stages: z.boolean().default(false),
      full_subsidy: z.boolean().default(false),
      estimate_stage: z.enum(['rough', 'detailed']).nullable().default(null),
      historical_marked: z.boolean().optional(),
      historical_marker_reason: z.string().nullable().optional(),
    }).nullable(),
    accounting_read_failed: z.boolean(),
    client_line_bound: z.boolean().default(false),
    client_line_name: z.string().nullable().default(null),
  })),
  total_count: money.nonnegative(),
  unknown_timeline_count: money.nonnegative(),
  unresolved_accounting_count: money.nonnegative(),
  unresolved_accounting_case_nos: z.array(z.string()).default([]),
  next_cursor: z.string().nullable(),
});
export type FinanceCaseListPage = z.infer<typeof financeCaseListSchema>;
export type FinanceCaseListStage = 'deposit' | 'first' | 'second' | 'scheme';
export type FinanceCaseListOrderStatus = 'in_service' | 'not_started' | 'completed' | 'terminated_without_service' | 'cancelled';
type FinanceCaseListRequest = {
  sub_tab: 'ongoing' | 'all';
  stage?: FinanceCaseListStage;
  order_status?: FinanceCaseListOrderStatus;
  timing: 'all' | 'action' | 'future';
  page_size: number;
  query_text?: string;
  after_case_no?: string;
};
export type CaseAccounting = z.infer<typeof caseDetail>;
export type AccountingWarning = z.infer<typeof warning>;
export type AccountingItem = z.infer<typeof item>;
export type CaseManualSupplementCommand = {
  bank: 'sinopac' | 'taishin';
  direction: 'client_receipt' | 'staff_salary' | 'client_refund' | 'government_subsidy';
  target_item: string;
  amount_ntd: number | string;
  transaction_date: string;
  reason?: string | null;
  settlement_mode?: 'exact' | 'partial' | 'overage';
};
export const statementColumns = ['帳號', '交易日', '計息日', '入帳日', '摘要', '幣別', '支出', '存入', '餘額', '票據號碼', '銷帳編號', '交易參考編號', '備註', '更正註記', '存摺備註'] as const;
function options(signal?: AbortSignal, cache?: RequestCache) { const token = sessionClient.getToken(); if (!token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。'); return { token, signal, cache }; }
function verify(data: CaseAccounting, caseNo: string) {
  if (data.case_no !== caseNo || data.pending_warning_count !== data.warnings.filter(row => !row.dismissed).length || new Set([...data.client_items, ...data.staff_items].map(row => row.identity)).size !== data.client_items.length + data.staff_items.length) throw new ApiDecodeError('案件帳務資料不一致。');
  if(data.arrangement)verifyArrangement(data.arrangement,caseNo);
  if(data.subsidy_plan)verifyPlan(data.subsidy_plan,caseNo);
  return data;
}
export const SubsidyPlanApplySchema = z.strictObject({case_no:z.string(),applied_version:z.number().int().positive(),plan:subsidyPlanSchema,manual_adjustment_reminder:z.string().nullable().optional()});
export const ArrangementApplySchema = z.strictObject({case_no:z.string(),applied_version:z.number().int().positive(),arrangement:arrangementSchema});
export const CaseAccountingWarningsSchema = z.array(caseDetail);
export const financeAccountingClient = {
  async queryCaseList(request: FinanceCaseListRequest, signal?: AbortSignal): Promise<FinanceCaseListPage> {
    const params = new URLSearchParams();
    for (const [name, value] of Object.entries(request)) {
      if (value !== undefined) params.set(name, String(value));
    }
    const page = decodePayload(envelope(financeCaseListSchema), await transport.get(
      '/api/v1/finance-import/accounting/case-list?' + params, options(signal),
    )).data;
    if (page.items.length > request.page_size || page.items.length > page.total_count
        || page.items.length !== new Set(page.items.map(row => row.order.case_no)).size
        || (page.next_cursor !== null && page.next_cursor !== page.items.at(-1)?.order.case_no)) {
      throw new ApiDecodeError('案件帳務清單分頁資料不一致。');
    }
    return page;
  },
  async previewSubsidyPlan(caseNo:string,command:SubsidyPlanCommand,signal?:AbortSignal){const result=decodePayload(envelope(subsidyPlanPreviewSchema),await transport.post(`/api/v1/finance-import/cases/${encodeURIComponent(caseNo)}/accounting/subsidy-plan/preview`,command,options(signal))).data;if(result.case_no!==caseNo||result.scheme!==command.scheme||result.plan_version!==command.expected_version)throw new ApiDecodeError('補助方案預檢與目前案件或版本不一致。');return result;},
  async subsidyPlan(caseNo:string,signal?:AbortSignal){return verifyPlan(decodePayload(envelope(subsidyPlanSchema),await transport.get(`/api/v1/finance-import/cases/${encodeURIComponent(caseNo)}/accounting/subsidy-plan`,options(signal))).data,caseNo);},
  async saveSubsidyPlan(caseNo:string,command:SubsidyPlanCommand,key:string){const result=decodePayload(envelope(SubsidyPlanApplySchema),await transport.post(`/api/v1/finance-import/cases/${encodeURIComponent(caseNo)}/accounting/subsidy-plan`,command,{...options(),headers:{'Idempotency-Key':key}})).data;if(result.case_no!==caseNo||result.applied_version!==command.expected_version+1||result.applied_version>result.plan.version)throw new ApiDecodeError('方案儲存結果與原操作不一致。');verifyPlan(result.plan,caseNo);return result;},

  async arrangement(caseNo:string,signal?:AbortSignal){return verifyArrangement(decodePayload(envelope(arrangementSchema),await transport.get(`/api/v1/finance-import/cases/${encodeURIComponent(caseNo)}/accounting/arrangement`,options(signal))).data,caseNo);},
  async confirmArrangement(caseNo:string,command:ArrangementCommand,key:string){
   const result=decodePayload(envelope(ArrangementApplySchema),await transport.post(`/api/v1/finance-import/cases/${encodeURIComponent(caseNo)}/accounting/arrangement`,command,{...options(),headers:{'Idempotency-Key':key}})).data;
   if(result.case_no!==caseNo||result.applied_version!==command.expected_version+1||result.applied_version>result.arrangement.version)throw new ApiDecodeError('安排儲存結果與原操作不一致。');
   verifyArrangement(result.arrangement,caseNo);return result;
  },
  async query(caseNo: string, signal?: AbortSignal, cache?: RequestCache) { return verify(decodePayload(envelope(caseDetail), await transport.get(`/api/v1/finance-import/cases/${encodeURIComponent(caseNo)}/accounting`, options(signal, cache))).data, caseNo); },
  async warnings(signal?: AbortSignal) { return decodePayload(envelope(CaseAccountingWarningsSchema), await transport.get('/api/v1/finance-import/accounting/warnings', options(signal))).data.map(row => verify(row, row.case_no)); },
  async dismiss(caseNo: string, source: AccountingWarning) {
    const { item_identity, kind, expected_ntd, actual_ntd, difference_ntd, source_version } = source;
    return verify(decodePayload(envelope(caseDetail), await transport.post(`/api/v1/finance-import/cases/${encodeURIComponent(caseNo)}/accounting/dismiss`, { item_identity, kind, expected_ntd, actual_ntd, difference_ntd, source_version }, options())).data, caseNo);
  },
  async duplicate(candidate: string, kept: string, key: string) {
    return decodePayload(envelope(receipt), await transport.post('/api/v1/finance-import/statements/duplicates', { candidate_identity: candidate, kept_identity: kept }, { ...options(), headers: { 'Idempotency-Key': key } })).data;
  },
  async download() { return transport.get<Blob>('/api/v1/finance-import/statements/export', { ...options(), responseType: 'blob', timeoutMs: 60000 }); },
  async downloadLegacyReferences() { return transport.get<Blob>('/api/v1/finance-import/statements/manual/export', { ...options(), responseType: 'blob', timeoutMs: 60000 }); },
  async manualSupplement(caseNo: string, command: CaseManualSupplementCommand, key: string) {
    return verify(decodePayload(envelope(caseDetail), await transport.post(`/api/v1/finance-import/cases/${encodeURIComponent(caseNo)}/manual-supplement`, command, { ...options(), headers: { 'Idempotency-Key': key } })).data, caseNo);
  },
};

export { arrangementSchema as CaseArrangementSchema, subsidyPlanSchema as CaseSubsidyPlanSchema, subsidyPlanPreviewSchema as SubsidyPlanPreviewSchema, caseDetail as CaseAccountingSchema, receipt as StatementCommandReceiptSchema };
