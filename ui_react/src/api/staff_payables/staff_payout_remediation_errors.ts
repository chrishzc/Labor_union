/**
 * File: staff_payout_remediation_errors.ts
 * Description: PAYOUT-001 工作台的 typed transport、schema、owner 與終態錯誤。
 */
import {
  ApiAbortError,
  ApiDecodeError,
  ApiError,
  ApiHttpError,
  ApiNetworkError,
  ApiTimeoutError,
  extractErrorMessage,
} from '../shared/typed_errors';

export class StaffPayoutRemediationError extends ApiError {
  public readonly name = 'StaffPayoutRemediationError';
  public readonly code: string;
  public readonly retryable: boolean;
  public readonly status?: number;
  constructor(
    code: string,
    message: string,
    retryable = false,
    status?: number,
  ) { super(message); this.code = code; this.retryable = retryable; this.status = status; }
}

const PAYOUT_BLOCKER_MESSAGES: Readonly<Record<string, string>> = {
  staff_obligation_root_settled: '這筆月嫂應付已由 Root 非現金結清，不能再核銷。',
  staff_payout_subsidy_scheme_conflict: '本案已確認不同補助方案。請回案件帳務核對原方案，本次沒有核銷或變更方案。',
  staff_payout_subsidy_scheme_selection_invalid: '方案二／三足額核銷只接受同一案件的一筆月嫂應付及一筆永豐出款。',
  staff_payout_subsidy_scheme_bank_source_unconfirmed: '銀行流水未確認為永豐出款，無法同步保存補助方案。',
  staff_payout_subsidy_scheme_full_settlement_required: '這個選項只允許足額核銷（含 0～100 元內扣手續費），請核對應付餘額和銀行實付。',
  staff_payout_subsidy_scheme_amount_missing: '本案正式補助金額尚未確認，請先核對補助來源。',
  full_subsidy_advance_not_allowed: '本案全額免自備，不可設定為先墊後退。',
  full_subsidy_scheme_source_conflict: '免自備安排與現有帳務不一致，請核對原收付款。',
  full_subsidy_direct_not_ready: '已有出款或補助金流，無法在本次核銷同步確認政府直發。',
  direct_arrangement_subsidy_cash_conflict: '本案已存在工會經手的補助金流，不能改為政府直接發放。',
  direct_arrangement_confirmation_required: '政府直發的條件尚未確認，請先核對正式金流。',
  subsidy_service_end_missing: '尚無正式服務結束日，這次只確認方案，不建立補助退款。',
  subsidy_return_lineage_ambiguous: '本案已有多筆補助退款，請先核對原退款。',
  subsidy_service_not_completed: '服務尚未完工，這次只確認方案，不建立補助退款。',
  staff_subsidy_split_selection_invalid: '補助方案一每次核對同一案件的一筆月嫂應付及一筆出款：客戶自備款用永豐，補助款用台新。',
  staff_subsidy_split_bank_source_unconfirmed: '原銀行流水未能證明為永豐或台新，無法分別核銷客戶自備款與補助款。請查核原匯入來源；重選補助方案不會修正來源。',
  staff_subsidy_split_plan_conflict: '本案已有不同補助方案，請先回案件帳務確認原方案及已成立的收付款。',
  staff_subsidy_split_amount_missing: '本案正式補助金額尚未確認，不能由銀行差額推算；請先補齊補助金額來源。',
  staff_subsidy_split_amount_conflict: '本案月嫂總應付、補助額或既有分配互相矛盾，無法核銷自備款；免自備案件請核對台新補助款。',
  staff_subsidy_split_refund_conflict: '本案已有客戶補助退款，請先確認既有退款與補助方案。',
  staff_subsidy_split_service_end_missing: '本案缺少正式服務結束日，無法確認補助款撥款日期，請先確認服務資料。',
  staff_bank_account_ambiguous: '銀行流水缺少收款帳號，或無法對應唯一有效的月嫂主要帳戶，請核對原流水與月嫂帳戶。',
  staff_memo_recipient_unconfirmed: '銀行備註中的月嫂姓名無法唯一確認，請核對原始備註與月嫂姓名。',
  staff_memo_case_mismatch: '銀行備註的案件編號與所選應付案件不符，請核對原始備註與應付款項。',
  cross_staff_allocation_forbidden: '銀行流水、收款帳戶與待付款項的月嫂歸屬不一致，請核對付款對象。',
  bank_transaction_date_missing: '原銀行流水缺少交易日，無法核銷月嫂付款，請先查核來源資料。',
  bank_currency_not_twd: '原銀行流水幣別不是新臺幣，無法核銷月嫂付款，請先查核來源資料。',
  outgoing_bank_fact_not_eligible: '原銀行出款未通過核銷資格檢查，原操作未留存更細的拒絕原因，請查核原流水。',
  subsidy_scheme_selection_required: '尚未設定補助方案，請先至案件帳務手動確認本案適用的補助方案，再進行核銷。',
  subsidy_direct_arrangement_active: '本案已設定為方案三（政府直接發放），不可核銷工會補助款。',
  full_subsidy_scheme_required: '待確認補助撥款方式：請先至案件帳務選擇方案一或方案三。',
  staff_subsidy_purpose_unconfirmed: '台新出款備註未標示補助用途且無對應方案紀錄，請先核對原交易。',
  subsidy_case_not_unique: '同筆補助流水對應到多筆案件，請人工確認歸屬案件。',
  bank_case_pairing_unavailable: '銀行流水與目標案件配對不一致，請重新核對來源流水。',
  subsidy_amount_not_positive: '補助金額須大於 0 元。',
  subsidy_confirmation_version_changed: '補助方案或案件資料已更新，請重新預覽後再確認。',
  staff_payout_difference_candidate_missing: '找不到符合條件的差額調整對象，請重新查詢待核銷項目。',
  staff_payout_difference_source_not_found: '找不到原始出款或銀行流水依據，請重新查詢原流水。',
  staff_overpayment_recovery_source_bank_fact_invalid: '溢付追償的原始銀行流水資料不完整，請先核對原流水。',
  government_subsidy_period_entry_required: '政府補助入款請改由「前往政府補助清單」入口核對。',
  government_subsidy_single_batch_required: '單次僅能核銷同一批政府補助撥款。',
  allocation_not_exact: '分配金額合計與銀行交易金額不一致，請重新核對。',
  client_refund_return_manual_correction_required: '客戶退款沖正請改用人工更正流程處理。',
  late_service_end_receipt_preview_stale: '預覽資料已過期，請重新預覽後再確認核銷。',
};

export const SINOPAC_PAYOUT_REASON_MESSAGES: Readonly<Record<string,string>> = {
  bank_transaction_date_missing: PAYOUT_BLOCKER_MESSAGES.bank_transaction_date_missing,
  bank_currency_not_twd: PAYOUT_BLOCKER_MESSAGES.bank_currency_not_twd,
  staff_payout_amount_mismatch: '銀行實付與本次待付合計不符合足額或100元內手續費條件，請核對差額；不足額或超付須選對應方式處理。',
  outgoing_staff_payout_amount_mismatch: '銀行實付與本次待付合計不符合足額或100元內手續費條件，請核對差額；不足額或超付須選對應方式處理。',
  outgoing_staff_payout_target_ambiguous: '舊紀錄未留存當次符合金額的候選數量，請核對款項與合計。',
  outgoing_staff_payout_multiple_fee_matches: '有多個單筆或合併付款集合符合金額及手續費條件，無法唯一選定，請人工選款。',
  outgoing_staff_payout_no_open_obligation: '已確認案件及月嫂，目前沒有未清待付款項。',
  due_date_missing: '待付款項缺少原預計撥款日，無法完成月份配對，請回本案核對。',
  staff_obligation_not_exactly_settled: '所選應付款狀態或本次分配不符合核銷條件，請重新查核目前款項與餘額；這不代表禁止部分付款。',
  staff_payout_difference_mode_invalid: '選取的不足額或超付方式與實際金額關係不符，請重新選擇核銷方式。',
};

export const TAISHIN_PAYOUT_REASON_MESSAGES: Readonly<Record<string,string>> = {
  ...SINOPAC_PAYOUT_REASON_MESSAGES,
  bank_transaction_date_missing: '原銀行流水缺少交易日，無法核銷台新月嫂補助付款。',
  bank_currency_not_twd: '原銀行流水幣別不是新臺幣，無法核銷台新月嫂補助付款。',
  outgoing_staff_payout_month_no_match: '交易日與預計撥款日都有值，但找不到同年月的未清待付款；請人工選款核對。',
  staff_memo_recipient_unconfirmed: '原銀行備註的月嫂姓名無法唯一確認，請查核原始備註與月嫂名冊；不以六碼或帳號代替月嫂姓名。',
  cross_staff_allocation_forbidden: '原銀行備註確認的月嫂與所選應付款月嫂不同，請核對付款對象及款項。',
  outgoing_staff_payout_name_ambiguous: '紀錄只保留月嫂姓名不唯一的辨識診斷，未留存當次核銷阻擋細節。',
  staff_bank_account_ambiguous: '紀錄只留有帳戶檢查原因；現行台新月嫂補助核銷不要求帳號，請重新核對原始備註姓名及款項。',
  staff_payable_not_found: '所選應付款已不存在或無法讀取，請重新查詢目前款項。',
  invalid_staff_payout_intent: '核銷的流水或款項選取不完整，請重新查詢並選款。',
  subsidy_scheme_selection_required: '尚未設定補助方案；若為台新月嫂補助出款，請先至案件帳務確認為方案一（補助轉交月嫂）後再核銷。',
};

export function staffPayoutBlockerMessage(code?: string | null, sourceBank?: string): string | undefined {
  if (code && ['staff_installment_funding_ambiguous', 'staff_installment_funding_unconfirmed', 'staff_installment_funding_conflict'].includes(code)) {
    if (sourceBank === 'sinopac') return '自備款與補助款分配待確認；若本案為方案一，可選「補助方案一：核銷自備款，補助款保留待付」預覽。金額或原付款來源仍有衝突時，須先核對來源，不以補助待付款當作手續費。';
    return '自備款與補助款的付款來源或已核銷分配無法確認，請分銀行核對正式分期及原付款；不以補助待付款當作手續費。';
  }
  const bankReasons = sourceBank === 'sinopac' ? SINOPAC_PAYOUT_REASON_MESSAGES : sourceBank === 'taishin' ? TAISHIN_PAYOUT_REASON_MESSAGES : {};
  return code ? bankReasons[code] ?? PAYOUT_BLOCKER_MESSAGES[code] : undefined;
}

export function mapStaffPayoutRemediationError(error: unknown): StaffPayoutRemediationError {
  if (error instanceof StaffPayoutRemediationError) return error;
  if (error instanceof ApiAbortError) return new StaffPayoutRemediationError('STAFF_PAYOUT_ABORTED', error.message);
  if (error instanceof ApiTimeoutError) return new StaffPayoutRemediationError('STAFF_PAYOUT_TIMEOUT', error.message, true);
  if (error instanceof ApiNetworkError) return new StaffPayoutRemediationError('STAFF_PAYOUT_NETWORK', error.message, true);
  if (error instanceof ApiDecodeError) return new StaffPayoutRemediationError('STAFF_PAYOUT_SCHEMA_MISMATCH', error.message);
  if (error instanceof ApiHttpError) {
    const splitReason = error.code === 'staff_subsidy_split_amount_conflict'
      && error.typedError?.domain_blockers.some(reason => reason !== error.code);
    const message = splitReason ? error.typedError?.message : staffPayoutBlockerMessage(error.code);
    return new StaffPayoutRemediationError(error.code, message ?? error.message, error.retryable, error.status);
  }
  return new StaffPayoutRemediationError('STAFF_PAYOUT_UNKNOWN', extractErrorMessage(error));
}
