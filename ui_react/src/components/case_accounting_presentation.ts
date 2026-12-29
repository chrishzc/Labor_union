import {ApiHttpError,formatApiMutationError,formatMutationErrorDetails} from '../api/shared/typed_errors';
import type {CaseAccounting} from '../api/finance_import/finance_accounting_client';

export const fullSubsidyPlanLabels = { split: '方案 1（補助款給月嫂）', direct: '方案 3（政府直撥給月嫂）' };
export const fullSubsidyDirectTarget = '政府將補助直接撥給月嫂';

export function noSubsidyRequired(progress: CaseAccounting['collection_progress']): boolean {
 return progress?.no_subsidy_required === true;
}

export function isStaffSettlementReason(reason: string): boolean {
 return reason.startsWith('staff_payroll_');
}

const accountingReasons: Record<string,string> = {
 staff_payroll_pending: '仍有月嫂應付尚未結清。',
 staff_payroll_missing: '仍有月嫂尚未建立正式應付。',
 staff_payroll_unverified: '月嫂應付或出款來源待核對。',
 staff_payroll_overpayment: '月嫂已出款金額有差額，請核對原出款。',
 client_refund_pending: '仍有客戶退款待出款。',
 client_collection_pending: '客戶款項尚未收齊。',
 subsidy_coverage_pending: '客戶補助抵充尚未完成。',
 subsidy_scheme_pending: '本案尚未確認補助方案。',
 subsidy_refund_not_established: '尚未建立應退還客戶的補助款。',
 zero_subsidy_funding_conflict: '本案補助金額為零，但仍有補助紀錄，請核對原付款、退款或分期。',
 subsidy_plan_not_required: '本案無政府補助，不需設定補助方案。',
 subsidy_coverage_stage_ambiguous: '本案已有多筆補助出款，原紀錄無法確認各筆抵充哪些款項。',
 subsidy_case_total_unknown: '缺少本案正式總額，補助方案待確認。',
 subsidy_amount_unknown: '缺少本案正式補助金額，補助方案待確認。',
 subsidy_amount_invalid: '本案補助金額與案件總額不符，請核對正式來源。',
 subsidy_receipt_missing: '尚無本案有效的客戶核銷實收。',
 subsidy_receipt_over_total: '客戶核銷實收已超過案件總額，請核對原收款。',
 subsidy_receipt_difference_mismatch: '案件總額與客戶實收的差額不等於本案補助。',
 subsidy_payout_missing: '已收全額，尚無同案已核銷的補助出款。',
 subsidy_payout_conflict: '同案有互相衝突的補助出款證據，請核對款項與對象。',
 subsidy_evidence_ambiguous: '收付款的案件或對象不唯一，請核對原交易。',
 subsidy_confirmation_evidence_changed: '原確認證據已變動，歷史方案保留，請核對目前有效的收付款。',
 full_subsidy_scheme_required: '待確認補助撥款方式：方案 1 或方案 3。',
 full_subsidy_advance_not_allowed: '全額免自備案件僅可選方案 1 或方案 3。',
 full_subsidy_scheme_source_conflict: '請先核對本案原收付與補助金額。',
 full_subsidy_direct_not_ready: '請核對本案既有補助金流及月嫂應付款，再確認政府直撥。',
 direct_arrangement_pending_subsidy_return: '本案仍有待付補助退款。若確定未曾出款，請返回案件點「差額調整」，在「差額處理與人工金額更正」選擇這筆補助退款並確認不用再補付／退款，再重試方案三。',
 direct_arrangement_subsidy_cash_conflict: '本案已有工會經手補助金流（G／P台／R台），不可設定方案三政府直接發放。',
 historical_client_period_evidence_missing: '沒有原期款證據，請進案件明細核對。',
 client_payment_stages_incomplete: '缺少有效期款來源或期別不齊，請核對原期款。',
 historical_client_bank_reconciliation_required: '已有本案銀行收付款待核對，不能視為沒有收付或自行分配期款。',
 historical_client_cash_requires_review: '原收付款與免自備判定不相容，請核對原帳。',
 historical_subsidy_limit_missing: '缺少本案有效補助上限，免自備資格待確認。',
 historical_client_identity_missing: '缺少正式歷史身分，免自備資格待確認。',
 historical_service_hours_missing: '缺少已採納的整案服務時數，免自備資格待確認。',
 historical_original_client_amount_requires_review: '原客戶款項與免自備判定不相容，請核對原帳。',
 historical_client_payment_evidence_requires_review: '歷史付款證據與免自備判定不相容，請核對原來源。',
 historical_client_payment_evidence_stale: '歷史付款證據已過期待核對，不能視為目前已收或銀行入帳。',
 historical_client_finance_source_missing: '尚未確認正式歷史收付款來源，不能認定沒有收付。',
 historical_total_amount_missing: '缺少本案有效總額，免自備金額待確認。',
 historical_client_obligations_total_mismatch: '案件總額與目前客戶應繳期款合計不一致，核銷前請先透過差額調整採用最新計算或核對期款金額。',
 subsidy_amount_conflict: '政府補助更正或金額與免自備判定不相容，請核對正式來源。',
 staff_total_amount_conflict: '月嫂正式應付與本案總額不一致，請核對原帳。',
 original_client_amount_requires_review: '原客戶款項與免自備判定不相容，請核對原帳。',
 client_cash_requires_review: '原收付款與免自備判定不相容，請核對原帳。',
 scheduling_effective_generation_invalid: '排班來源版本無效，政府補助金額待確認。',
 pricing_policy_source_missing: '缺少本案有效費率政策，政府補助金額待確認。',
 eligibility_pending: '補助身分待確認，政府補助金額尚未確認。',
 service_volume_pending: '缺少正式服務量，政府補助金額待確認。',
 rate_snapshot_missing: '缺少有效費率快照，政府補助金額待確認。',
 amount_not_integer: '政府補助金額計算不是整數，請核對來源。',
 subsidy_case_source_missing: '未取得本案正式補助計算來源，金額待確認。',
 unique_assignment_required: '歷史月嫂指派歸屬待確認。',
 service_basis_missing: '缺少歷史服務量依據。',
 rate_policy_not_found: '缺少本案有效計薪費率。',
 binding_conflict: '歷史月嫂或款項歸屬有衝突。',
 original_payment_preserved: '保留原應付與付款來源，差額待核對。',
 installment_date_pending: '原應付日期尚未形成。',
 historical_payroll_due_date_missing: '原正式應付缺少到期日，金額與付款紀錄保留。',
 historical_payroll_funding_source_missing: '單筆應付尚缺可證實的付款來源，預計日待確認。',
 historical_payroll_funding_pending: '月嫂付款來源與補助流向尚未確認，預計付款日與分期保留待確認。',
 historical_payroll_funding_conflict: '補助流向與正式款項來源待查，預計付款日與分期保留待確認。',
 historical_payroll_installment_date_pending: '原正式來源分期缺少到期日。',
 historical_payroll_assignment_source_missing: '缺少歷史月嫂指派來源。',
 historical_payroll_assignment_source_ambiguous: '歷史月嫂指派來源不唯一，請核對歸屬。',
 historical_payroll_service_attribution_missing: '多人服務量尚未按月嫂正式採納，不能分攤整案服務量。',
 historical_payroll_service_basis_missing: '缺少本人的歷史服務量依據。',
 payroll_rate_policy_not_found: '缺少本人的有效計薪費率。',
 historical_payroll_end_date_missing: '缺少已採納的歷史結束日，預計付款日待確認。',
 historical_payroll_obligation_not_established: '已有計薪來源，正式應付尚未建立。',
 historical_payroll_unique_assignment_required: '歷史月嫂指派歸屬待確認。',
 historical_payroll_obligation_binding_conflict: '現有應付與歷史指派不一致，請核對原應付歸屬。',
 historical_payroll_settled_source_required: '本案已帳務完成，請核對原應付及付款證據。',
 historical_payroll_nonpositive_amount: '計薪結果須大於零，請核對服務與費率來源。',
 historical_attribution_funding_review_required: '正式班表有服務日期，但原月嫂應付的付款來源或分期仍待核對，這次未重建薪資。',
 historical_attribution_actual_payout_evidence_missing: '原帳已有歷史付款紀錄，但缺少可核對的實付證明，這次未重建薪資。',
 historical_payroll_attribution_pending: '請在原歷史服務歸屬更正查核應付及付款證據。',
 historical_payroll_baseline_preview_unmatched: '尚未查回對應指派的計薪試算。',
 historical_service_not_completed: '歷史服務尚未完成，請在完工後查核正式應付。',
 subsidy_scheme_selection_required: '尚未設定補助方案，請先至案件帳務手動確認本案適用的補助方案，再進行核銷。',
 subsidy_direct_arrangement_active: '本案已設定為方案三（政府直接發放），不可核銷工會補助款。',
 subsidy_service_end_missing: '缺少正式服務結束日，無法推算補助到期日。',
 subsidy_return_lineage_ambiguous: '本案存在多筆補助退款紀錄，請先核對原退款項目。',
 staff_subsidy_split_selection_invalid: '缺少月嫂應付總額或分期依據，無法拆分自備款與補助款。',
 staff_subsidy_primary_service_missing: '缺少可核對的月嫂服務日或時數，無法確認由哪位月嫂承接補助。',
 staff_subsidy_primary_capacity_insufficient: '服務最多的月嫂應付不足以承接全額補助，請先核對各月嫂薪資與補助。',

 direct_arrangement_confirmation_required: '請先確認政府直接發放補助安排。',
 staff_subsidy_purpose_unconfirmed: '台新出款備註未標示補助用途且無對應方案紀錄，請先核對原交易。',
 subsidy_case_not_unique: '同筆補助流水對應到多筆案件，請人工確認歸屬案件。',
 bank_case_pairing_unavailable: '銀行流水與目標案件配對不一致，請重新核對來源流水。',
 subsidy_amount_not_positive: '補助金額須大於 0 元。',
 subsidy_confirmation_version_changed: '補助方案或案件資料已更新，請重新預覽後再確認。',
 government_subsidy_period_entry_required: '政府補助入款請改由「前往政府補助清單」入口核對。',
 government_subsidy_single_batch_required: '單次僅能核銷同一批政府補助撥款。',
 allocation_not_exact: '分配金額合計與銀行交易金額不一致，請重新核對。',
 client_refund_return_manual_correction_required: '客戶退款沖正請改用人工更正流程處理。',
 late_service_end_receipt_preview_stale: '預覽資料已過期，請重新預覽後再確認核銷。',
 historical_payable_payment_evidence_exists: '本案已有月嫂出款、核銷或結清紀錄，已凍結不可補建未付應付。',
 historical_accounting_already_marked: '本案已標記帳務結清，不能補建退款。',
 historical_case_already_settled: '本案已完成歷史結清，不可補建或更正應付。',
 historical_payable_case_not_open: '僅「歷史訂單－服務完成」案件可補建或更正未付應付。',
 historical_payable_already_exists: '此月嫂已有正式應付紀錄，請改用「更正應付」。',
 historical_payable_assignment_not_unique: '本案該月嫂排班紀錄不唯一，請先至排班確認。',
 historical_payable_evidence_required: '請填寫大於 0 的金額與原帳務依據。',
 historical_payable_requires_owner_review: '本筆應付已有拆期、核銷或人工異動，請先人工查核。',
 historical_payable_target_changed: '應付版本已更新，請重新讀取後再試。',
 historical_payable_unchanged: '金額與付款日皆未變更，無須重複儲存。',
 case_list_accounting_unavailable: '無法讀取這筆案件的正式帳務，請開啟案件核對原紀錄。',
 case_list_evidence_unavailable: '無法核對原入出款憑證或銀行流水。',
 case_list_pricing_unavailable: '缺少可用的案件費率或計價條件。',
 case_list_schedule_unavailable: '缺少可辨識的正式班表或服務日期。',
 case_list_marker_unreadable: '無法辨識原結案標記，請核對案件的結清紀錄。',
 case_list_coverage_unavailable: '客戶應收與已登錄的補助核銷不一致，請核對期款與抵充金額。',
 case_list_client_balance_unavailable: '無法確認應收期款的金額、歸屬或未收餘額。',
 case_list_staff_payables_unavailable: '無法核對月嫂應付、加班薪資或指派人員。',
 case_list_subsidy_unavailable: '缺少可用的補助資格、服務時數或補助金額。',
 case_list_subsidy_plan_unavailable: '無法辨識本案補助方案或其確認紀錄。',
 case_list_collection_unavailable: '無法確認目前應收期別、實收或剩餘待收。',
 case_list_payment_terms_unavailable: '無法核對付款條件或原期款安排。',
 subsidy_coverage_projection_stale: '期款目前的應收餘額與原補助核銷紀錄不一致。',
 invalid_obligation_facts: '原應收款的期別或金額不完整，請核對正式期款。',
 invalid_coverage_lineage: '補助核銷紀錄無法對回原應收期款。',
 target_not_found: '補助核銷所對應的期款已找不到。',
 gross_basis_not_verified: '尚無可核對的原應收金額，無法確認補助抵充。',
 coverage_exceeds_available: '補助抵充金額已超過該期未收餘額。',
 case_pricing_birth_source_ambiguous: '原問卷與更正紀錄的胎數互相衝突，無法選用費率。',
 case_pricing_bound_policy_missing: '找不到這筆案件已綁定的計價政策。',
 case_pricing_override_missing: '找不到本案正式的人工計價更正紀錄。',
 case_pricing_rate_authority_invalid: '本案費率來源與正式計價規則不符。',
 staff_payment_projection_missing: '缺少月嫂出款或未付餘額的正式紀錄。',

};
export function hasAccountingReason(reason:string):boolean {
 return Object.prototype.hasOwnProperty.call(accountingReasons, reason);
}
export function isChineseUserMessage(message:string | null | undefined):boolean {
 if (!message) return false;
 const trimmed = message.trim();
 return /[\u4e00-\u9fff]/.test(trimmed) && !/^[a-z0-9_.:-]+$/i.test(trimmed);
}
export function formatAccountingReasonForUser(reason:string, fallback = '帳務來源待核對。'):string {
 return hasAccountingReason(reason) ? accountingReasons[reason] : fallback;
}
// Read failures preserve the structured, user-facing business rejection.
// Never render transport/raw exception messages when the typed contract is absent.
export function formatAccountingQueryError(error:unknown,fallback:string):string {
 if (!(error instanceof ApiHttpError)) return fallback;
 const typed = formatApiMutationError(error);
 if (typed) return typed;
 if (error.status === 503 && error.typedError?.category === 'unavailable') {
  const details = error.typedError;
  return formatMutationErrorDetails({
   message:details.message,code:details.code,fieldErrors:details.field_errors,domainBlockers:details.domain_blockers,
  });
 }
 return error.status === 409 || error.status === 422
  ? formatAccountingReasonForUser(error.code, fallback)
  : fallback;
}

export function accountingReason(reason:string):string {
 return accountingReasons[reason] ?? `帳務來源待核對（${reason}）。`;
}

// Only known codes may be translated. Unexpected exception text is never
// treated as user-facing copy, even when it contains Chinese.
const caseListReviewSources: Readonly<Record<string, string>> = {
 case_list_evidence_unavailable: '原憑證與銀行流水',
 case_list_pricing_unavailable: '訂單價格與費率',
 case_list_schedule_unavailable: '正式班表與服務日期',
 case_list_marker_unreadable: '歷史結案標記',
 case_list_coverage_unavailable: '客戶補助核銷／期款餘額異常',
 case_list_client_balance_unavailable: '客戶期款與帳務餘額',
 case_list_staff_payables_unavailable: '月嫂應付、加班與指派人員',
 case_list_subsidy_unavailable: '補助資格與金額',
 case_list_subsidy_plan_unavailable: '補助方案確認',
 case_list_collection_unavailable: '收款進度統整',
 case_list_payment_terms_unavailable: '付款條件與原期款',
};

export function caseListAccountingReview(reasons: readonly string[]) {
 const category = reasons.find(reason => Object.hasOwn(caseListReviewSources, reason));
 const source = category ? caseListReviewSources[category] : '案件帳務';
 const details = reasons
  .filter(reason => !Object.hasOwn(caseListReviewSources, reason) && reason !== 'case_list_accounting_unavailable')
  .map(reason => formatAccountingReasonForUser(reason, ''))
  .filter(Boolean);
 return {
  source,
  details: details.length
   ? [...new Set(details)]
   : [formatAccountingReasonForUser(category ?? 'case_list_accounting_unavailable')],
 };
}

export function unallocatedPaymentLabel(kind:string):string {
 if(kind==='receipt')return '原收款';
 if(kind==='refund')return '原退款';
 if(kind==='refund_reversal')return '退款沖正';
 if(kind==='reversal')return '沖正';
 return '原收付款';
}

export function isDirectSubsidyArrangement(data: CaseAccounting): boolean {
 return data.arrangement?.events.at(-1)?.action === 'confirm_direct'
   || data.subsidy_plan?.events.at(-1)?.scheme === 'direct';
}
