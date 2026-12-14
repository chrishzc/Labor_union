/**
 * File: import_retry.test.tsx
 * Description: 驗證銀行對帳單匯入、自動核銷結果輪詢、預覽狀態保留與失敗重試生命週期。
 */
import {fireEvent, render, screen, waitFor} from '@testing-library/react';
import {beforeEach, describe, expect, it, vi} from 'vitest';
import {FinancePage} from '../../../../../../../pages/FinancePage';
import {FinanceWorkbookSnapshot, financeImportMutationClient, type FinanceImportBatchPreview} from '../../../../../../../api/finance_import/finance_import_mutation_client';
import {financeImportQueryClient} from '../../../../../../../api/finance_import/finance_import_query_client';

vi.mock('../../../../../../../api/finance_import/finance_import_mutation_client', async original => ({
  ...await original<typeof import('../../../../../../../api/finance_import/finance_import_mutation_client')>(),
  financeImportMutationClient: {ingest:vi.fn(), preview:vi.fn(), apply:vi.fn(), queryBatchOutcome:vi.fn(), queryIngestionOutcome:vi.fn()},
}));
vi.mock('../../../../../../../api/finance_import/finance_import_query_client',()=>({financeImportQueryClient:{listBankTransactions:vi.fn(),listImportHistory:vi.fn()}}));
vi.mock('../../../../../../../components/UnsavedChanges',()=>({useUnsavedDraft:vi.fn(),useUnsavedNavigation:()=>({requestLeave:(action:()=>void)=>action()})}));
vi.mock('../../../../../../../components/FinanceStatementArchive',()=>({FinanceStatementArchive:()=>null}));
const staffDirectory=vi.hoisted(()=>({status:'ready',people:new Map(),refresh:vi.fn(),labels:{label:()=>'',compare:()=>0}}));
vi.mock('../../../../../../../components/StaffIdentityProvider',()=>({useStaffIdentityDirectory:()=>staffDirectory,useStaffIdentityLabels:()=>staffDirectory.labels}));

const fingerprint='a'.repeat(64);
const preview={batch_identity:'finance-import-batch:32',batch_version:0,preview_fingerprint:fingerprint,
  source_content_digest:'b'.repeat(64),classifier_version:'finance-transaction-classifier-v4',fingerprint_version:'v1',
  counts:{source_rows:1,canonical_created:1,duplicate_occurrences:0,ready_dispatch:1,existing:0,manual_review:0,business_pending:0,blocked:0},
  dispatch_summaries:[],rows:[],blocking_codes:[],apply_allowed:true} as FinanceImportBatchPreview;

beforeEach(()=>{
  vi.clearAllMocks();window.history.replaceState(null,'','#finance?tab=finance-import');
  vi.spyOn(FinanceWorkbookSnapshot,'fromFile').mockResolvedValue({sha256:'b'.repeat(64)} as FinanceWorkbookSnapshot);
  vi.mocked(financeImportMutationClient.ingest).mockResolvedValue({batch_identity:preview.batch_identity} as Awaited<ReturnType<typeof financeImportMutationClient.ingest>>);
  vi.mocked(financeImportMutationClient.preview).mockResolvedValue(preview);
  vi.mocked(financeImportMutationClient.apply).mockResolvedValue({job_id:'job-1',status_url:'/api/v1/jobs/job-1',replayed:false});
  vi.mocked(financeImportMutationClient.queryBatchOutcome).mockResolvedValue({job_id:'job-1',status:'failed',attempt_count:1,max_attempts:3,result_reference:null,receipt:null});
  vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({items:[],pending_count:0,next_before_row_id:null});
});

function chooseWorkbook(){
  render(<FinancePage/>);
  fireEvent.change(screen.getByLabelText('選擇銀行交易明細工作簿'),{target:{files:[new File(['fixture'],'statement.xlsx',{type:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'})]}});
  fireEvent.click(screen.getByRole('button',{name:'匯入銀行交易明細'}));
}

function exposeIngestedRow(classification: string, direction: 'incoming' | 'outgoing', bank: 'sinopac' | 'taishin') {
  vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({
    items: [{
      row_id: 41, row_identity: 'finance-import-row:41', transaction_date: '2026-10-20',
      bank, direction, amount_ntd: 12000, classification_type: classification, status: 'pending',
      disposition: 'business_pending', review_reason: null, available_actions: [], reference: 'Sheet1#2',
      counterparty_name: null, cases: [],
    }], pending_count: 1, next_before_row_id: null,
  });
}

async function expectNotDispatched(reason: RegExp) {
  await waitFor(() => expect(screen.getAllByText(reason).some(element => element.checkVisibility())).toBe(true));
  expect(financeImportMutationClient.preview).toHaveBeenCalledOnce();
  expect(financeImportMutationClient.apply).not.toHaveBeenCalled();
  expect(financeImportMutationClient.queryBatchOutcome).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: '確認套用本次明細' })).not.toBeInTheDocument();
}

describe('finance import operation identity after an observed result',()=>{
  it('offers both Excel extensions and sends a selected .xls workbook to ingestion', async () => {
    vi.mocked(FinanceWorkbookSnapshot.fromFile).mockRestore();
    const file = new File(['fixture'], 'statement.xls', {type: 'application/vnd.ms-excel'});
    render(<FinancePage/>);
    const picker = screen.getByLabelText('選擇銀行交易明細工作簿');
    expect(picker.getAttribute('accept')?.split(',')).toEqual(expect.arrayContaining(['.xlsx', '.xls']));
    fireEvent.change(picker, {target: {files: [file]}});
    fireEvent.click(screen.getByRole('button', {name: '匯入銀行交易明細'}));
    await waitFor(() => expect(financeImportMutationClient.ingest).toHaveBeenCalledWith(
      expect.objectContaining({filename: file.name, contentType: file.type}), expect.anything(),
    ));
  });

  it.each(['advance', 'sharedName', 'split'] as const)('submits a resolved automatic subsidy match on upload (%s)', async (kind) => {
    const split = kind === 'split';
    const checked: FinanceImportBatchPreview = { ...preview, rows: [{
      row_identity: 'finance-import-row:41', canonical_fact_version: 0, amount_ntd: 11970,
      classification_type: split ? 'staff_payout' : 'client_subsidy_return', disposition: kind === 'advance' ? 'business_pending' : 'create', target_identities: ['payment:1'],
      evidence: kind === 'sharedName' ? ['taishin_client_subsidy_shared_name_in_memo'] : [],
      available_actions: ['reconcile'], integrity_violations: [],
      fingerprint_collision: false, formal_reference_conflict: false,
      subsidy_preflight: { case_no: '115000001', scheme: split ? 'split' : 'advance', subsidy_ntd: 12000,
        total_ntd: 30000, confirmation_only: false, payable_amount_ntd: 12000,
        payable_due_date: '2026-11-15', bank_cash_ntd: 11970, transfer_fee_ntd: 30,
        settlement_ntd: 12000, remaining_ntd: 0, blocker: null },
    }] };
    if (kind === 'advance') checked.counts = {...checked.counts, ready_dispatch:0, business_pending:1};
    vi.mocked(financeImportMutationClient.preview).mockResolvedValue(checked);
    chooseWorkbook();
    if (kind !== 'advance') {
      await waitFor(() => expect(financeImportMutationClient.apply).toHaveBeenCalledOnce());
      expect(vi.mocked(financeImportMutationClient.apply).mock.calls[0][0]).toBe(checked);
      return;
    }
    await waitFor(() => expect(financeImportMutationClient.preview).toHaveBeenCalledWith(checked.batch_identity, expect.any(AbortSignal), undefined, true));
    expect(screen.queryByRole('region', { name: '補助處理預檢' })).not.toBeInTheDocument();
    expect(financeImportMutationClient.apply).not.toHaveBeenCalled();
    expect(financeImportMutationClient.queryBatchOutcome).not.toHaveBeenCalled();
  });

  it('shows the blocked subsidy reason without dispatching Apply', async () => {
    exposeIngestedRow('client_subsidy_return', 'outgoing', 'taishin');
    vi.mocked(financeImportMutationClient.preview).mockResolvedValue({ ...preview,
      counts: { ...preview.counts, ready_dispatch: 0, business_pending: 1 }, rows: [{
        row_identity: 'finance-import-row:41', canonical_fact_version: 0, amount_ntd: 11970,
        classification_type: 'client_subsidy_return', disposition: 'business_pending', target_identities: ['client:1'],
        evidence: [], available_actions: [], integrity_violations: [], fingerprint_collision: false,
        formal_reference_conflict: false, pending_reason: 'subsidy_advance_not_due',
        subsidy_preflight: { case_no: '115000001', scheme: 'advance', subsidy_ntd: 12000,
          total_ntd: 30000, confirmation_only: false, payable_amount_ntd: null,
          payable_due_date: null, bank_cash_ntd: 11970, transfer_fee_ntd: null,
          settlement_ntd: null, remaining_ntd: null, blocker: '客戶實際墊款依據不足' },
      }] });
    chooseWorkbook();
    await expectNotDispatched(/出款日在正式預計退款月份之前/);
    expect(screen.queryByRole('region', { name: '補助處理預檢' })).not.toBeInTheDocument();
  });

  it.each([
    ['staff_payout', 'outgoing_staff_payout_amount_mismatch', /銀行實付與本次待付合計不符合足額/],
    ['client_refund', 'outgoing_client_refund_amount_mismatch', /待退款項不符/],
  ] as const)('shows a pending-only %s reason without dispatching Apply', async (classification, reason, message) => {
    exposeIngestedRow(classification, 'outgoing', 'taishin');
    const pending: FinanceImportBatchPreview = {
      ...preview, counts: { ...preview.counts, ready_dispatch: 0, business_pending: 1 },
      rows: [{
        row_identity: 'finance-import-row:41', canonical_fact_version: 0, amount_ntd: 12000,
        classification_type: classification, disposition: 'business_pending', target_identities: ['payment:1'],
        evidence: [], available_actions: ['resolve_owning_domain_target'], integrity_violations: [],
        fingerprint_collision: false, formal_reference_conflict: false, pending_reason: reason,
      }],
    };
    vi.mocked(financeImportMutationClient.preview).mockResolvedValue(pending);
    chooseWorkbook();
    await expectNotDispatched(message);
  });

  it('shows candidate installments for a review-only batch without dispatching Apply', async () => {
    exposeIngestedRow('client_receipt', 'incoming', 'sinopac');
    const pending = {
      ...preview, counts: { ...preview.counts, ready_dispatch: 0, business_pending: 1 },
      rows: [{
        row_identity: 'finance-import-row:41', canonical_fact_version: 0, amount_ntd: 12000,
        classification_type: 'client_receipt', disposition: 'business_pending', target_identities: [],
        evidence: [], available_actions: [], integrity_violations: [], fingerprint_collision: false,
        formal_reference_conflict: false, client_receipt_review: {
          reason: 'sinopac_client_receipt_multiple_same_month_exact', candidates: [
            { obligation_identity: 'first', obligation_type: 'first', due_date: '2026-10-19' },
            { obligation_identity: 'second', obligation_type: 'second', due_date: '2026-10-27' },
          ],
        },
      }],
    };
    vi.mocked(financeImportMutationClient.preview).mockResolvedValue(pending);
    chooseWorkbook();
    await expectNotDispatched(/第一期（到期日 2026-10-19）、第二期（到期日 2026-10-27）/);
  });

  it('allows a new confirmed submission after known failure, without reusing the failed job key',async()=>{
    chooseWorkbook();
    await screen.findByText('未完成銷帳，請查看未銷帳明細與原因。');
    const button=screen.getByRole('button',{name:'匯入銀行交易明細'});
    expect(button).toBeEnabled();
    fireEvent.click(button);
    await waitFor(()=>expect(financeImportMutationClient.apply).toHaveBeenCalledTimes(2));
    const [first,second]=vi.mocked(financeImportMutationClient.apply).mock.calls;
    expect(first[0].preview_fingerprint).toBe(second[0].preview_fingerprint);
    expect(first[2].idempotencyKey).not.toBe(second[2].idempotencyKey);
    expect(financeImportMutationClient.preview).toHaveBeenCalledTimes(2);
  });

  it('keeps the original command identity when acceptance is still unknown',async()=>{
    vi.mocked(financeImportMutationClient.apply).mockRejectedValueOnce(new Error('connection unavailable'));
    chooseWorkbook();
    fireEvent.click(await screen.findByRole('button',{name:'以原操作確認匯入結果'}));
    await waitFor(()=>expect(financeImportMutationClient.apply).toHaveBeenCalledTimes(2));
    const [first,second]=vi.mocked(financeImportMutationClient.apply).mock.calls;
    expect(second[2].idempotencyKey).toBe(first[2].idempotencyKey);
    expect(second[2].correlationId).toBe(first[2].correlationId);
    expect(second[1]).toBe(first[1]);
    expect(financeImportMutationClient.preview).toHaveBeenCalledTimes(1);
  });

  it('looks up a failed upload with the original key before allowing another upload', async () => {
    vi.mocked(financeImportMutationClient.ingest).mockRejectedValueOnce(new Error('response lost'));
    vi.mocked(financeImportMutationClient.queryIngestionOutcome).mockResolvedValue({
      status: 'rolled_back', receipt: null, source_content_digest: 'b'.repeat(64),
      error_code: 'finance_import_processing_failed', phase: 'staging',
    });
    chooseWorkbook();
    const lookup = await screen.findByRole('button', { name: '查詢原次匯入結果' });
    expect(screen.getByRole('button', { name: '匯入銀行交易明細' })).toBeDisabled();
    fireEvent.click(lookup);
    await screen.findByText('已確認原次匯入失敗，流水未保存。');
    expect(financeImportMutationClient.queryIngestionOutcome).toHaveBeenCalledWith(
      vi.mocked(financeImportMutationClient.ingest).mock.calls[0][1],
    );
    expect(financeImportMutationClient.ingest).toHaveBeenCalledOnce();
    expect(financeImportMutationClient.preview).not.toHaveBeenCalled();
  });

  it('resends the same upload with its original key when no result is recorded', async () => {
    vi.mocked(financeImportMutationClient.ingest).mockRejectedValueOnce(new Error('request lost'));
    vi.mocked(financeImportMutationClient.queryIngestionOutcome).mockResolvedValue({
      status: 'unknown', receipt: null, source_content_digest: null, error_code: null, phase: null,
    });
    chooseWorkbook();
    fireEvent.click(await screen.findByRole('button', { name: '查詢原次匯入結果' }));
    fireEvent.click(await screen.findByRole('button', { name: '以原操作重送同一檔案' }));
    await waitFor(() => expect(financeImportMutationClient.ingest).toHaveBeenCalledTimes(2));
    const [first, retry] = vi.mocked(financeImportMutationClient.ingest).mock.calls;
    expect(retry[1]).toEqual(first[1]);
  });

  it('preserves batchPreview summary after successful outcome and does not register workbook file as unsaved form field', async () => {
    const { useUnsavedDraft } = await import('../../../../../../../components/UnsavedChanges');
    vi.mocked(financeImportMutationClient.queryBatchOutcome).mockResolvedValue({
      job_id: 'job-1', status: 'succeeded', attempt_count: 1, max_attempts: 3, result_reference: null,
      receipt: { batch_identity: preview.batch_identity, resulting_batch_version: 1,
        preview_fingerprint: fingerprint, reconciled_count: 1, existing_count: 0, pending_count: 0 },
    });
    chooseWorkbook();
    expect(await screen.findByText(/本次自動核銷 1 筆/)).toBeVisible();
    const draftCalls = vi.mocked(useUnsavedDraft).mock.calls;
    expect(draftCalls.length).toBeGreaterThan(0);
    for (const [, draft] of draftCalls) {
      expect(draft).not.toHaveProperty('待匯入檔案');
    }
  });
});
