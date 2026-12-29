import { describe, expect, it } from 'vitest';
import {
  accountingReason,
  formatAccountingReasonForUser,
  formatAccountingQueryError,
  hasAccountingReason,
  isChineseUserMessage,
} from '../components/case_accounting_presentation';
import { mapStaffPayoutRemediationError, staffPayoutBlockerMessage } from '../api/staff_payables/staff_payout_remediation_errors';
import { ApiHttpError } from '../api/shared/typed_errors';

describe('finance and reconciliation Traditional Chinese error mappings (v2)', () => {
  it('translates PR #496 and #498 subsidy, freeze, and historical payable codes without raw English', () => {
    const codes = [
      'subsidy_scheme_selection_required',
      'subsidy_direct_arrangement_active',
      'subsidy_service_end_missing',
      'subsidy_return_lineage_ambiguous',
      'staff_subsidy_split_selection_invalid',
      'direct_arrangement_confirmation_required',
      'historical_payable_payment_evidence_exists',
      'historical_case_already_settled',
      'government_subsidy_period_entry_required',
      'allocation_not_exact',
    ];
    for (const code of codes) {
      expect(hasAccountingReason(code)).toBe(true);
      const message = accountingReason(code);
      expect(message).not.toContain(code);
      expect(message).toMatch(/[\u4e00-\u9fff]/);
    }
  });

  it('never leaks raw English codes for unlisted preview blockers or backend save errors', () => {
    const unknownBlocker = 'some_future_unmapped_blocker_code';
    const previewMsg = formatAccountingReasonForUser(unknownBlocker, '本案給付條件尚待核對');
    expect(previewMsg).toBe('本案給付條件尚待核對');
    expect(previewMsg).not.toContain(unknownBlocker);

    expect(isChineseUserMessage('unmapped_backend_english_error')).toBe(false);
    expect(isChineseUserMessage('Invalid subsidy state')).toBe(false);
    expect(isChineseUserMessage('請先核對本案既有款項與補助流向。')).toBe(true);
  });

  it('uses the known accounting code instead of raw, unstructured query exception text', () => {
    const error = new ApiHttpError(422, 'subsidy_plan_not_required', 'private diagnostic');
    expect(formatAccountingQueryError(error, '重新查詢')).toBe('本案無政府補助，不需設定補助方案。');
    expect(formatAccountingQueryError(new ApiHttpError(422,'unexpected_code','private diagnostic'), '重新查詢')).toBe('重新查詢');
  });

  it('shows explicitly structured unavailable causes but never internal diagnostic text', () => {
    const payload = {
      category: 'unavailable', code: 'accounting_scope_unavailable',
      message: '部分銀行款跨統計範圍，請核對原始款項。',
      field_errors: [], domain_blockers: [], retryable: true, correlation_id: 'synthetic', current_version: null,
    };
    expect(formatAccountingQueryError(new ApiHttpError(503,payload.code,'private diagnostic',true,
      {detail:{error:payload}}), '重新查詢')).toContain('部分銀行款跨統計範圍，請核對原始款項。');
    expect(formatAccountingQueryError(new ApiHttpError(500,'unexpected_error','private diagnostic',false,
      {detail:{error:{...payload,category:'internal',code:'unexpected_error',message:'private diagnostic'}}}), '重新查詢')).toBe('重新查詢');
  });

  it('does not recommend scheme 2 for generic/full-subsidy subsidy_scheme_selection_required and tailors Taishin staff payout guidance', () => {
    const genericMsg = accountingReason('subsidy_scheme_selection_required');
    expect(genericMsg).toContain('尚未設定補助方案');
    expect(genericMsg).not.toContain('方案二');

    const taishinStaffMsg = staffPayoutBlockerMessage('subsidy_scheme_selection_required', 'taishin');
    expect(taishinStaffMsg).toContain('方案一');
    expect(taishinStaffMsg).not.toContain('方案二');

    const mapped = mapStaffPayoutRemediationError(
      new ApiHttpError(422, 'subsidy_scheme_selection_required', 'subsidy_scheme_selection_required', false),
    );
    expect(mapped.message).toContain('尚未設定補助方案');
    expect(mapped.message).not.toContain('subsidy_scheme_selection_required');
    expect(mapped.message).not.toContain('方案二');
  });
  it('shows the specific server-side split conflict while preserving the shared public code', () => {
    const code = 'staff_subsidy_split_amount_conflict';
    const mapped = mapStaffPayoutRemediationError(new ApiHttpError(422, code, 'generic transport fallback', false, {
      detail: {error: {
        code, category: 'domain_blocked', message: '客戶實收超過方案一的自備款，請核對已收款與一般退款。',
        field_errors: [], domain_blockers: ['staff_subsidy_split_customer_self_pay_exceeded'],
        retryable: false, correlation_id: 'split-preview', current_version: null,
      }},
    }));
    expect(mapped.code).toBe(code);
    expect(mapped.message).toContain('客戶實收超過');
    expect(mapped.message).not.toContain('月嫂總應付');
    expect(mapStaffPayoutRemediationError(new ApiHttpError(422, code, 'fallback')).message).toContain('月嫂總應付');
  });

});
