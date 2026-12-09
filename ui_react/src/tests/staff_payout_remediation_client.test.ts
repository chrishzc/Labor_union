/**
 * File: staff_payout_remediation_client.test.ts
 * Description: 驗證 PAYOUT-001 client 的 strict Query／Preview／Apply／Job contract。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { sessionClient } from '../api/auth/session_client';
import { staffPayoutRemediationClient } from '../api/staff_payables/staff_payout_remediation_client';
import { StaffPayoutRemediationError } from '../api/staff_payables/staff_payout_remediation_errors';
import type { StaffPayoutPreview } from '../api/staff_payables/staff_payout_remediation_schemas';

const response = (data: unknown, status = 200) => ({ ok: status >= 200 && status < 300, status, statusText: 'OK', headers: new Headers({ 'content-type': 'application/json' }), json: async () => ({ success: true, message: 'ok', data, error: null }) });
const preview: StaffPayoutPreview = {
  event_type: 'payout', staff_payables_version: 4, bank_facts_version: 8,
  candidate: {
    staff_id: 11, bank_total: { amount: 12000 }, obligation_total: { amount: 12000 },
    allocations: [{ bank_fact_identity: 'bank:91', obligation_identity: 'obligation:11:CASE-1', amount: { amount: 12000 } }],
    fingerprint: 'a'.repeat(64), events: [{ identity: 'event:1', event_type: 'payout', status: 'succeeded', staff_id: 11, amount: { amount: 12000 }, finance_import_fact_identity: 'bank:91', reversal_of_event_identity: null }],
    obligation_links: [{ event_identity: 'event:1', obligation_identity: 'obligation:11:CASE-1', allocated_amount: { amount: 12000 } }],
    resulting_status: 'completed', difference_mode: null, recovery: null,
  }, preview_fingerprint: 'b'.repeat(64),
};


describe('PAYOUT-001 remediation client', () => {
  const originalFetch = globalThis.fetch;
  beforeEach(() => sessionClient.setSession('payout-token', { id: 7, username: 'admin', display_name: 'Admin', role: 'admin' }));
  afterEach(() => { globalThis.fetch = originalFetch; sessionClient.clearSession(); vi.restoreAllMocks(); });

  it.each([
    ['subsidy_advance', 'advance'], ['subsidy_direct', 'direct'],
  ] as const)('選擇 %s 時，預覽與 Apply 走足額核銷並帶方案 %s', async (differenceMode, scheme) => {
    globalThis.fetch = vi.fn().mockResolvedValueOnce(response(preview))
      .mockResolvedValueOnce(response({ job_id: 'scheme-job', status_url: '/api/v1/jobs/scheme-job' }, 202));
    const selection = { financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'], differenceMode };
    const checked = await staffPayoutRemediationClient.preview(selection);
    await staffPayoutRemediationClient.apply(checked, selection, '', {idempotencyKey:'same-command',correlationId:'scheme'});
    const [previewCall, applyCall] = vi.mocked(globalThis.fetch).mock.calls;
    expect(previewCall[0]).toBe('/api/v1/staff-payables/payout/preview');
    expect(applyCall[0]).toBe('/api/v1/staff-payables/payout/apply');
    for (const call of [previewCall, applyCall]) {
      const body = JSON.parse(String(call[1]?.body));
      expect(body.confirm_subsidy_scheme).toBe(scheme);
      expect(body.confirm_subsidy_split).toBeUndefined();
      expect(body.mode).toBeUndefined();
    }
    expect(JSON.parse(String(applyCall[1]?.body)).preview_fingerprint).toBe(checked.preview_fingerprint);
  });

  it('台新多案沿用正式核銷入口，保留各案方案和分期變更的預覽', async () => {
    const subsidySplits = [{ case_no: 'CASE-2', total_ntd: 15_000, subsidy_ntd: 8_000,
      client_remaining_ntd: 7_000, subsidy_remaining_ntd: 8_000, client_due_date: '2026-07-15',
      subsidy_due_date: '2026-08-15', confirms_scheme_one: true, establishes_installments: true }];
    globalThis.fetch = vi.fn().mockResolvedValueOnce(response({ ...preview, subsidy_splits: subsidySplits }))
      .mockResolvedValueOnce(response({ job_id: 'combined-job', status_url: '/api/v1/jobs/combined-job' }, 202));
    const selection = { financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1', 'obligation:11:CASE-2'], confirmTaishinCombined: true as const };
    const checked = await staffPayoutRemediationClient.preview(selection);
    expect(checked.subsidy_splits).toEqual(subsidySplits);
    await staffPayoutRemediationClient.apply(checked, selection, '', { idempotencyKey: 'same-command', correlationId: 'combined' });
    const [previewCall, applyCall] = vi.mocked(globalThis.fetch).mock.calls;
    expect(previewCall[0]).toBe('/api/v1/staff-payables/payout/preview');
    expect(applyCall[0]).toBe('/api/v1/staff-payables/payout/apply');
    const expected = { finance_import_row_ids: [91], obligation_identities: selection.obligationIdentities, confirm_taishin_combined: true };
    expect(JSON.parse(String(previewCall[1]?.body))).toEqual(expected);
    expect(JSON.parse(String(applyCall[1]?.body))).toMatchObject({ ...expected, preview_fingerprint: checked.preview_fingerprint });
  });

  it('方案一選項走原正式付款入口並將共同確認旗標帶入Preview與背景Apply', async () => {
    globalThis.fetch = vi.fn().mockResolvedValueOnce(response(preview))
      .mockResolvedValueOnce(response({ job_id: 'split-job', status_url: '/api/v1/jobs/split-job' }, 202));
    const selected = { financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'], differenceMode: 'subsidy_split' as const };
    const checked = await staffPayoutRemediationClient.preview(selected);
    await staffPayoutRemediationClient.apply(checked, selected, '', {idempotencyKey:'split-one',correlationId:'split-one'});
    const calls = vi.mocked(globalThis.fetch).mock.calls;
    expect(calls[0][0]).toBe('/api/v1/staff-payables/payout/preview');
    expect(calls[1][0]).toBe('/api/v1/staff-payables/payout/apply');
    for (const call of calls) {
      const body = JSON.parse(String(call[1]?.body));
      expect(body.confirm_subsidy_split).toBe(true);
      expect(body.mode).toBeUndefined();
      expect(body.subsidy_ntd).toBeUndefined();
    }
  });

  it.each(['staff_bank_account_ambiguous', 'staff_memo_recipient_unconfirmed', 'cross_staff_allocation_forbidden', 'bank_transaction_date_missing', 'bank_currency_not_twd'])(
    'preserves the actual preview and formal failure cause: %s', async code => {
      globalThis.fetch = vi.fn().mockResolvedValueOnce({ ok: false, status: 409, statusText: 'Conflict',
        headers: new Headers({ 'content-type': 'application/json' }), json: async () => ({ detail: { error: {
          category: 'domain_blocked', code, message: 'Staff payout facts do not permit a formal ledger event.',
          correlation_id: 'synthetic-preview', field_errors: [], domain_blockers: [code], retryable: false, current_version: null,
        } } }),
      }).mockResolvedValueOnce(response({ job_id: 'job-1', status: 'failed', command_type: 'staff_payout_apply', attempt_count: 1, max_attempts: 3,
        outcome: { kind: 'failure', schema_version: 1, error: { category: 'domain_blocked', code,
          message: 'Staff payout facts do not permit a formal ledger event.', correlation_id: 'synthetic-apply', retryable: false, domain_blockers: [code] } } }));
      const error = await staffPayoutRemediationClient.preview({ financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'] }).catch(value => value);
      expect(error.code).toBe(code);
      const job = await staffPayoutRemediationClient.queryJob('job-1');
      expect(job.outcome).toMatchObject({ kind: 'failure', error: { code } });
    },
  );

  it('Preview／Apply 使用正式 endpoint、版本、fingerprint 與冪等 headers', async () => {
    globalThis.fetch = vi.fn()
      .mockResolvedValueOnce(response(preview))
      .mockResolvedValueOnce(response({ job_id: 'job-1', status_url: '/api/v1/jobs/job-1' }, 202));
    const selected = { financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'] };
    const received = await staffPayoutRemediationClient.preview(selected);
    expect(received.preview_fingerprint).toBe('b'.repeat(64));
    await staffPayoutRemediationClient.apply(received, selected, '電話核對後核銷既有銀行事實', { idempotencyKey: 'payout.apply:one', correlationId: 'payout-correlation' });
    const calls = vi.mocked(globalThis.fetch).mock.calls;
    expect(calls[0][0]).toBe('/api/v1/staff-payables/payout/preview');
    expect(JSON.parse(String(calls[0][1]?.body))).toEqual({ finance_import_row_ids: [91], obligation_identities: ['obligation:11:CASE-1'] });
    expect(calls[1][0]).toBe('/api/v1/staff-payables/payout/apply');
    expect(JSON.parse(String(calls[1][1]?.body))).toMatchObject({ expected_staff_payables_version: 4, expected_bank_facts_version: 8, preview_fingerprint: 'b'.repeat(64), reason: '電話核對後核銷既有銀行事實' });
    expect(calls[1][1]?.headers).toMatchObject({ Authorization: 'Bearer payout-token', 'Idempotency-Key': 'payout.apply:one', 'X-Correlation-ID': 'payout-correlation' });
  });

  it.each(['underpayment', 'overpayment'] as const)('差額模式 %s 使用明確入口且理由選填', async (differenceMode) => {
    globalThis.fetch = vi.fn().mockResolvedValueOnce(response(preview)).mockResolvedValueOnce(response({ job_id: 'job-diff', status_url: '/api/v1/jobs/job-diff' }, 202));
    const selected = { financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'], differenceMode };
    const received = await staffPayoutRemediationClient.preview(selected);
    await staffPayoutRemediationClient.apply(received, selected, '', { idempotencyKey: 'payout.difference:one', correlationId: 'difference-test' });
    const calls = vi.mocked(globalThis.fetch).mock.calls;
    expect(calls[0][0]).toBe('/api/v1/staff-payables/payout-difference/preview');
    expect(calls[1][0]).toBe('/api/v1/staff-payables/payout-difference/apply');
    expect(JSON.parse(String(calls[1][1]?.body))).toMatchObject({ mode: differenceMode, reason: '' });
  });

  it.each([0, 30, 100])('接受正式預覽回傳的匯款手續費 %s 元並保留原金額', async fee => {
    const wire = { ...preview, candidate: { ...preview.candidate,
      bank_total: { amount: 12000 - fee }, transfer_fee: { amount: fee } } };
    globalThis.fetch = vi.fn().mockResolvedValueOnce(response(wire));
    const received = await staffPayoutRemediationClient.preview({ financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'] });
    expect(received.candidate).toMatchObject({ bank_total: { amount: 12000 - fee },
      obligation_total: { amount: 12000 }, transfer_fee: { amount: fee } });
    expect(received.preview_fingerprint).toBe(preview.preview_fingerprint);
  });

  it.each([{ amount: -1 }, { amount: 1.5 }, { amount: 30, extra: true }])('手續費仍須符合封閉的整數金額契約 %j', async transfer_fee => {
    globalThis.fetch = vi.fn().mockResolvedValueOnce(response({ ...preview, candidate: { ...preview.candidate, transfer_fee } }));
    await expect(staffPayoutRemediationClient.preview({ financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'] }))
      .rejects.toMatchObject({ code: 'STAFF_PAYOUT_SCHEMA_MISMATCH' });
  });

  it('Job terminal 嚴格解碼並拒絕錯誤 command 或 identity', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(response({ job_id: 'job-1', status: 'succeeded', command_type: 'staff_payout_apply', attempt_count: 1, max_attempts: 3, outcome: { kind: 'success', schema_version: 1, result_reference: 'staff_payout:11' } }));
    await expect(staffPayoutRemediationClient.queryJob('job-1')).resolves.toMatchObject({ status: 'succeeded' });
    globalThis.fetch = vi.fn().mockResolvedValue(response({ job_id: 'job-1', status: 'succeeded', command_type: 'wrong', attempt_count: 1, max_attempts: 3, outcome: null }));
    await expect(staffPayoutRemediationClient.queryJob('job-1')).rejects.toMatchObject({ code: 'STAFF_PAYOUT_SCHEMA_MISMATCH' });
  });

  it.each(['not_found', 'forbidden'])('Job 保留 canonical %s 業務拒絕結果', async (category) => {
    globalThis.fetch = vi.fn().mockResolvedValue(response({ job_id: 'job-1', status: 'failed', command_type: 'staff_payout_apply', attempt_count: 1, max_attempts: 3, outcome: { kind: 'failure', schema_version: 1, error: { category, code: 'owner_rejected', message: '無法執行此工作。', retryable: false, correlation_id: 'isolated-job', domain_blockers: [] } } }));
    await expect(staffPayoutRemediationClient.queryJob('job-1')).resolves.toMatchObject({ status: 'failed', outcome: { error: { category } } });
  });

  it('拒絕空白／重複 selection、超長理由與無登入，且不發送 request', async () => {
    const fetch = vi.fn(); globalThis.fetch = fetch;
    await expect(staffPayoutRemediationClient.preview({ financeImportRowIds: [91, 91], obligationIdentities: ['obligation:11:CASE-1'] })).rejects.toBeInstanceOf(StaffPayoutRemediationError);
    await expect(staffPayoutRemediationClient.preview({ financeImportRowIds: [91], obligationIdentities: ['  '] })).rejects.toBeInstanceOf(StaffPayoutRemediationError);
    await expect(staffPayoutRemediationClient.apply(preview, { financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'] }, 'x'.repeat(501), { idempotencyKey: 'x', correlationId: 'y' })).rejects.toBeInstanceOf(StaffPayoutRemediationError);
    sessionClient.clearSession();
    await expect(staffPayoutRemediationClient.preview({ financeImportRowIds: [91], obligationIdentities: ['obligation:11:CASE-1'] })).rejects.toMatchObject({ code: 'STAFF_PAYOUT_UNAUTHENTICATED' });
    expect(fetch).not.toHaveBeenCalled();
  });
});
