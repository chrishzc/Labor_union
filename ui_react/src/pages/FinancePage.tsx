/**
 * File: FinancePage.tsx
 * Description: 呈現帳務四大工作區（案件帳務、銀行對帳、政府補助清單、每月帳務）並協調銀行對帳單匯入與自動核銷生命週期。
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useUnsavedDraft, useUnsavedNavigation } from '../components/UnsavedChanges';
import { useStaffIdentityLabels } from '../components/StaffIdentityProvider';
import { notifyCaseAccountingChanged, subscribeCaseAccountingChanges } from '../api/shared/case_accounting_changes';
import { useAdminOperationsViews } from './admin_operations_view_cache';
import { Drawer } from '../components/Drawer';
import './FinancePage.css';
import { ApiHttpError, extractErrorMessage } from '../api/shared/typed_errors';
import { FinanceWorkbookSnapshot, financeImportMutationClient, type FinanceImportBatchOutcome, type FinanceImportBatchPreview, type FinanceImportJobAccepted, type FinanceWorkbookIngestionReceipt } from '../api/finance_import/finance_import_mutation_client';
import { FinanceImportQueryError } from '../api/finance_import/finance_import_query_errors';

import { FinanceCaseList } from '../components/FinanceCaseList';
import { FinanceGovernmentSubsidyList } from '../components/FinanceGovernmentSubsidyList';
import { FinanceMonthlyAccounting } from '../components/FinanceMonthlyAccounting';
import type { HistoricalPayableAuditItem } from '../api/accounts_payable/accounts_payable_query_schemas';
import { HistoricalPayableEditor, HistoricalPayableLookup } from '../components/HistoricalPayableReview';
import { taipeiDate } from '../shared/taipeiTime';
import { monthlyAccountingClient, type AccountingRange } from '../api/finance_import/monthly_accounting_client';
import type { FinanceBankTransaction } from '../api/finance_import/finance_import_query_schemas';
import { financeImportQueryClient } from '../api/finance_import/finance_import_query_client';
import { bankReconciliationUnavailableReason, bankReviewRoute, isBlockedTerminalReceipt, isTaishinStaffSubsidy } from '../adapters/finance/finance_import_query_adapter';
import { SubsidyPeriodWorkbench } from '../components/SubsidyPeriodWorkbench';
import { FinanceCaseAccounting } from '../components/FinanceCaseAccounting';
import { StaffPayoutRemediationWorkbench } from '../components/StaffPayoutRemediationWorkbench';
import { FinanceImportCorrectionForm } from '../components/FinanceImportCorrectionForm';
import { BankTransactionFacts, BankTransactionReviewActions, FinanceBankReconciliationWorkspace, SubsidyBankReview } from '../components/FinanceBankReconciliationWorkspace';
import { PaymentReceiptNoticeWorkbench } from '../components/PaymentReceiptNoticeWorkbench';

export type FinanceTab = 'case-accounting' | 'finance-import' | 'government-list' | 'monthly';
type LoadState<T> = { kind: 'idle' | 'loading' } | { kind: 'ready'; data: T } | { kind: 'empty' } | { kind: 'error'; message: string } | { kind: 'unavailable'; message: string };
type IngestionCommand = Parameters<typeof financeImportMutationClient.queryIngestionOutcome>[0];
const FINANCE_OUTCOME_POLL_LIMIT = 10;
const FINANCE_OUTCOME_POLL_DELAY_MS = 500;

function canApplyImportedBatch(preview: FinanceImportBatchPreview): boolean {
  return preview.apply_allowed && preview.counts.ready_dispatch > 0;
}

function normalizeFinanceTab(tab: string | null, overdue: boolean, hasCaseNo: boolean): FinanceTab {
  if (overdue) return 'case-accounting';
  if (!tab) return hasCaseNo ? 'case-accounting' : 'case-accounting';
  switch (tab) {
    case 'finance-import':
    case 'bank':
    case 'pending':
      return 'finance-import';
    case 'government-list':
    case 'subsidy-advance':
      return 'government-list';
    case 'monthly':
    case 'payment-destination':
    case 'payments':
    case 'staff-payables':
    case 'receipt-notices':
      return 'monthly';
    case 'case-accounting':
    case 'client-receipts':
    case 'receipts':
    case 'accounting-warnings':
    default:
      return 'case-accounting';
  }
}

function financeErrorMessage(error: unknown, fallback: string, reloadable = false): string {
  const detail = error !== null && typeof error === 'object'
    ? error as Record<string, unknown>
    : {};
  const code = String(detail.code ?? detail.name ?? '').toLowerCase();
  const status = Number(detail.status ?? detail.statusCode ?? 0);

  if (status === 401 || code.includes('unauthenticated')) return '請先登入後再執行此操作。';
  if (status === 403 || code.includes('forbidden')) return '目前帳號無法執行此操作，請洽系統管理員。';
  if (status === 409 || code.includes('stale') || code.includes('conflict') || code.includes('mismatch')) {
    return reloadable ? '資料已更新，請重新載入（已輸入內容將保留）。' : '資料已變更，請重新整理後再儲存。';
  }
  if (status >= 500 || code.includes('unavailable') || code.includes('network') || code.includes('timeout')) {
    return '服務暫時無法使用，請稍後再試。';
  }
  if (code.includes('file_type')) return '檔案格式不符，請選擇 .xlsx 或 .xls 銀行交易明細工作簿。';
  if (code.includes('file_empty')) return '選擇的工作簿沒有內容，請重新選擇檔案。';
  if (code.includes('file_too_large')) return '選擇的工作簿超過允許大小，請改用較小的檔案。';
  if (code.includes('file_changed')) return '工作簿內容已變更，請重新選擇並上傳。';
  if (code.includes('sha256_unavailable')) return '目前無法核對工作簿內容，請重新選擇檔案後再試。';
  const message = typeof detail.message === 'string' && detail.message.trim() ? detail.message.trim() : '';
  if (message && message !== fallback) return message;
  return fallback;
}

export const FinancePage: React.FC = () => {
  const views = useAdminOperationsViews();
  const { requestLeave } = useUnsavedNavigation();
  useStaffIdentityLabels();
  const [entry] = useState(() => {
    const params = new URLSearchParams(window.location.hash.split('?')[1] ?? '');
    const explicitSubTab = params.get('subtab');
    return {
      tab: params.get('tab'),
      overdue: params.get('view') === 'overdue',
      caseNo: (params.get('case_no') ?? '').slice(0, 50),
      fromWorkbench: params.get('from') === 'workbench',
      settlementFocus: params.get('focus'),
      subTab: explicitSubTab === 'all' ? ('all' as const) : ('ongoing' as const),
      hasExplicitSubTab: explicitSubTab === 'all' || explicitSubTab === 'ongoing',
      receiptNotice: Boolean(params.get('receipt_stage') || params.get('settlement_identity') || params.get('tab') === 'receipt-notices'),
    };
  });
  const [activeTab, setActiveTabState] = useState<FinanceTab>(() => (
    entry.tab || entry.overdue || entry.caseNo
      ? normalizeFinanceTab(entry.tab, entry.overdue, Boolean(entry.caseNo))
      : (views.finance.selection.activeTab ?? 'case-accounting')
  ));
  const setActiveTab = (next: FinanceTab) => {
    views.finance.selection.activeTab = next;
    setActiveTabState(next);
  };
  const [caseDrawer, setCaseDrawer] = useState(entry.caseNo);
  const deferredCaseListRefresh = useRef(false);
  const [caseFromBankDetail, setCaseFromBankDetail] = useState(false);
  const [payableReview, setPayableReview] = useState<HistoricalPayableAuditItem | null>(null);
  const [payableRecheckCases, setPayableRecheckCases] = useState<ReadonlySet<string>>(() => new Set());
  const [bankReview, setBankReview] = useState<FinanceBankTransaction | null>(null);
  const [bankReviewCurrent, setBankReviewCurrent] = useState<LoadState<FinanceBankTransaction>>({ kind: 'idle' });
  const [bankCaseView, setBankCaseView] = useState<string | null>(null);
  const [bankReviewManual, setBankReviewManual] = useState(false);
  const [bankReviewReturning, setBankReviewReturning] = useState(false);
  const [cancellationPosted, setCancellationPosted] = useState(false);
  const [bankReviewBusy, setBankReviewBusy] = useState(false);
  const [bankRowActionBusy, setBankRowActionBusy] = useState(false);
  const [caseClientName, setCaseClientName] = useState('');
  const [monthlyRange, setMonthlyRange] = useState<AccountingRange | undefined>(
    () => views.finance.selection.monthlyRange ?? undefined,
  );

  const openCase = (caseNo: string) => {
    closeCase();
    setCaseClientName('');
    setCaseDrawer(caseNo);
  };

  const openBankReview = (row: FinanceBankTransaction) => {
    if (row.status !== 'pending') return;
    closeCase();
    setBankReview(row);
    void refreshBankReview(row);
  };

  const closeCase = () => {
    if (deferredCaseListRefresh.current) {
      deferredCaseListRefresh.current = false;
      views.invalidateWorkbench();
      setReload(value => value + 1);
    }
    controllers.current.get('bank-review-row')?.abort();
    setCaseDrawer('');
    setCaseFromBankDetail(false);
    setPayableReview(null);
    setBankReview(null);
    setBankReviewCurrent({ kind: 'idle' });
    setBankCaseView(null);
    setBankReviewManual(false);
    setBankReviewReturning(false);
    setCancellationPosted(false);
    clearScopedBankPreview();
  };

  const openGovernmentList = () => requestLeave(() => {
    closeCase();
    setActiveTab('government-list');
  });

  const bankReviewPosted = () => {
    const row = bankReviewCurrent.kind === 'ready' ? bankReviewCurrent.data : null;
    const target = row?.reconciliation_target;
    const serviceEndCaseNo = row?.service_end_receipt_case_no;
    if (serviceEndCaseNo) {
      notifyCaseAccountingChanged(serviceEndCaseNo);
      setBankCaseView(serviceEndCaseNo);
      return;
    }
    if (target && row && (row.classification_type === 'client_receipt'
      || row.classification_type === 'client_subsidy_return' || isTaishinStaffSubsidy(row))) {
      notifyCaseAccountingChanged(target.case_no);
      setBankCaseView(target.case_no);
      return;
    }
    closeCase();
    if (target?.obligation_identities.some(id => id.startsWith('client-cancellation:'))) {
      setCaseDrawer(target.case_no);
      setCancellationPosted(true);
    }
    setReload(value => value + 1);
    requestAnimationFrame(() => document.querySelector<HTMLElement>('[data-bank-reconciliation-focus]')?.focus({ preventScroll: true }));
  };

  const [financeWorkbook, setFinanceWorkbook] = useState<File | null>(null);
  const [ingestion, setIngestion] = useState<LoadState<FinanceWorkbookIngestionReceipt>>({ kind: 'idle' });
  const [batchPreview, setBatchPreview] = useState<LoadState<FinanceImportBatchPreview>>({ kind: 'idle' });
  const [automaticBatch, setAutomaticBatch] = useState(false);
  const [reviewRowIdentity, setReviewRowIdentity] = useState<string | null>(null);
  const [unconfirmedIngestion, setUnconfirmedIngestion] = useState<IngestionCommand | null>(null);
  const [ingestionRecordMissing, setIngestionRecordMissing] = useState(false);
  const [applyReason, setApplyReason] = useState('');
  const [importBusy, setImportBusy] = useState(false);
  const [applyJob, setApplyJob] = useState<LoadState<FinanceImportJobAccepted>>({ kind: 'idle' });
  const [batchOutcome, setBatchOutcome] = useState<LoadState<FinanceImportBatchOutcome>>({ kind: 'idle' });
  const [reload, setReload] = useState(0);
  const [openAccountingBusy, setOpenAccountingBusy] = useState(false);
  const openAccountingInFlight = useRef(false);
  const [openAccountingNotice, setOpenAccountingNotice] = useState<{ message: string; error: boolean; blockedCases?: string[]; changes?: string } | null>(null);
  const refreshOpenAccounting = async () => {
    if (openAccountingInFlight.current) return;
    openAccountingInFlight.current = true;
    setOpenAccountingBusy(true);
    setOpenAccountingNotice(null);
    try {
      const result = await monthlyAccountingClient.refreshOpenAccounting();
      views.invalidateFinance();
      setReload(value => value + 1);
      const summary = `已掃描 ${result.scanned_cases} 筆，更新 ${result.updated_cases} 筆（略過 ${result.skipped_root_or_settled_cases} 筆 Root 核銷或已結清）`;
      const blocked = result.blocked_settlement_cases;
      setOpenAccountingNotice({
        message: summary + (blocked.length ? `，另有 ${blocked.length} 筆需人工核對。` : '。')
          + (result.failed_cases ? `另有 ${result.failed_cases} 筆未完成，請由管理員核對。` : ''),
        changes: (result.rebalanced_installments ? `已整理 ${result.rebalanced_installments} 筆分期。` : '')
          + (result.recomputed_principal_cases ? `已重算 ${result.recomputed_principal_cases} 筆案件本金。` : '')
          + (result.created_subsidy_refunds ? `已建立 ${result.created_subsidy_refunds} 筆補助退款。` : '')
          + (result.retired_subsidy_installments ? `已清理 ${result.retired_subsidy_installments} 筆舊補助分期。` : '')
          + (result.created_subsidy_coverage_receipts ? `已補記 ${result.created_subsidy_coverage_receipts} 筆補助抵充。` : ''),
        blockedCases: blocked,
        error: result.failed_cases > 0,
      });
    } catch (error) {
      setOpenAccountingNotice({
        message: error instanceof ApiHttpError && error.status >= 400 && error.status < 500 && error.status !== 408
          ? extractErrorMessage(error)
          : '無法確認帳務整理是否完成。畫面上的現有資料仍保留，請稍後重新查詢目前帳務。',
        error: true,
      });
    } finally {
      openAccountingInFlight.current = false;
      setOpenAccountingBusy(false);
    }
  };

  const onCaseAccountingChanged = (mode?: 'snapshot') => {
    if (mode === 'snapshot') deferredCaseListRefresh.current = true;
    else setReload(value => value + 1);
  };
  useEffect(() => subscribeCaseAccountingChanges(() => {
    views.invalidateFinance();
    setReload(value => value + 1);
  }), [views]);
  const controllers = useRef(new Map<string, AbortController>());
  const sequences = useRef(new Map<string, number>());
  const financeApplyCommandByPreview = useRef(new Map<string, { idempotencyKey: string; correlationId: string; reason: string }>());
  const financeApplyInFlight = useRef(false);
  const submittedFinanceCommand = batchPreview.kind === 'ready'
    ? financeApplyCommandByPreview.current.get(batchPreview.data.preview_fingerprint)
    : undefined;
  const displayedApplyReason = submittedFinanceCommand?.reason ?? applyReason;
  const confirmedImportReceipt = batchOutcome.kind === 'ready' && batchOutcome.data.status === 'succeeded' ? batchOutcome.data.receipt : null;
  const bankBatchLocked = reviewRowIdentity !== null && (applyJob.kind === 'loading' || batchOutcome.kind === 'loading'
    || (submittedFinanceCommand !== undefined && batchOutcome.kind !== 'ready'));
  const bankDrawerBusy = bankReviewBusy || bankRowActionBusy || bankBatchLocked;

  useEffect(() => () => controllers.current.forEach((controller) => controller.abort()), []);

  useEffect(() => {
    const onHashChange = () => {
      const hash = window.location.hash;
      if (!hash.startsWith('#finance')) return;
      const params = new URLSearchParams(hash.split('?')[1] ?? '');
      const tab = params.get('tab');
      const overdue = params.get('view') === 'overdue';
      const caseNo = (params.get('case_no') ?? '').slice(0, 50);
      setActiveTab(normalizeFinanceTab(tab, overdue, Boolean(caseNo)));
      if (caseNo) {
        setCaseDrawer(caseNo);
      }
    };
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const start = (key: string) => {
    controllers.current.get(key)?.abort();
    const controller = new AbortController();
    controllers.current.set(key, controller);
    const sequence = (sequences.current.get(key) ?? 0) + 1;
    sequences.current.set(key, sequence);
    return { controller, sequence };
  };
  const current = (key: string, sequence: number, controller: AbortController) =>
    sequences.current.get(key) === sequence && !controller.signal.aborted;

  const clearScopedBankPreview = () => {
    if (!reviewRowIdentity) return;
    controllers.current.get('batch-preview')?.abort();
    controllers.current.get('batch-outcome')?.abort();
    setReviewRowIdentity(null);
    setBatchPreview({ kind: 'idle' });
    setApplyJob({ kind: 'idle' });
    setBatchOutcome({ kind: 'idle' });
  };

  const refreshBankReview = async (row: FinanceBankTransaction, manual = false) => {
    const request = start('bank-review-row');
    clearScopedBankPreview();
    setBankReviewCurrent({ kind: 'loading' });
    try {
      const page = await financeImportQueryClient.listBankTransactions({ transaction_status: 'all', row_id: row.row_id },
        { signal: request.controller.signal });
      if (!current('bank-review-row', request.sequence, request.controller)) return;
      const fresh = page.items.find(item => item.row_id === row.row_id);
      if (!fresh) {
        setBankReviewCurrent({ kind: 'error', message: '查無原銀行流水，請重新查詢。' });
        return;
      }
      setBankReview(fresh);
      setBankReviewCurrent({ kind: 'ready', data: fresh });
      const route = bankReviewRoute(fresh, manual);
      if (route.kind === 'subsidy-batch') void previewBankBatch(route.batchIdentity, undefined, false, fresh.row_identity);
    } catch (error) {
      if (current('bank-review-row', request.sequence, request.controller)) {
        setBankReviewCurrent({ kind: 'error', message: financeErrorMessage(error, '無法讀取原銀行流水，請重新查詢。', true) });
      }
    }
  };

  const ingestWorkbook = async (original?: IngestionCommand) => {
    if (importBusy || (unconfirmedIngestion && !original)) return;
    if (financeWorkbook === null) { setIngestion({ kind: 'error', message: '請先選擇 .xlsx 或 .xls 銀行交易明細工作簿。' }); return; }
    setImportBusy(true);
    setIngestion({ kind: 'loading' }); setBatchPreview({ kind: 'idle' }); setApplyJob({ kind: 'idle' }); setBatchOutcome({ kind: 'idle' });
    setIngestionRecordMissing(false);
    let command: IngestionCommand | null = null;
    try {
      const snapshot = await FinanceWorkbookSnapshot.fromFile(financeWorkbook);
      if (original && original.sourceDigest !== snapshot.sha256) {
        setIngestion({ kind: 'error', message: '檔案內容與原次匯入不同，請查詢原次結果。' });
        return;
      }
      command = original ?? {
        idempotencyKey: `ui-finance-ingest-${crypto.randomUUID()}`,
        correlationId: `ui-finance-ingest-${crypto.randomUUID()}`,
        sourceDigest: snapshot.sha256,
      };
      const receipt = await financeImportMutationClient.ingest(snapshot, command);
      setUnconfirmedIngestion(null);
      setIngestion({ kind: 'ready', data: receipt });
      await previewImportedBatch(receipt);
    } catch (error) {
      const status = error instanceof FinanceImportQueryError ? error.status : undefined;
      if (command && (status === undefined || status >= 500 || status === 408)) {
        setUnconfirmedIngestion(command);
        setIngestion({ kind: 'error', message: '本次匯入結果尚未確認，請查詢原次結果。' });
      } else {
        setReload(value => value + 1);
        setIngestion({ kind: 'error', message: financeErrorMessage(error, '銀行交易明細上傳失敗，請確認檔案。', true) });
      }
    } finally { setImportBusy(false); }
  };

  const lookupIngestion = async () => {
    if (!unconfirmedIngestion || importBusy) return;
    setImportBusy(true);
    setIngestionRecordMissing(false);
    try {
      const outcome = await financeImportMutationClient.queryIngestionOutcome(unconfirmedIngestion);
      if (outcome.status === 'committed' && outcome.receipt) {
        setUnconfirmedIngestion(null);
        setIngestion({ kind: 'ready', data: outcome.receipt });
        await previewImportedBatch(outcome.receipt);
      } else if (outcome.status === 'rolled_back') {
        setUnconfirmedIngestion(null);
        setIngestion({ kind: 'error', message: '已確認原次匯入失敗，流水未保存。' });
        setReload(value => value + 1);
      } else {
        setIngestionRecordMissing(true);
        setIngestion({ kind: 'error', message: '尚未查到原次匯入結果。可以稍後再查，或以原操作重送同一份檔案。' });
      }
    } catch (error) {
      setIngestion({ kind: 'error', message: financeErrorMessage(error, '暫時無法查詢原次匯入，請稍後再試。') });
    } finally { setImportBusy(false); }
  };

  const previewBankBatch = async (batchIdentity: string, selections?: Record<string, string>, applyReady = false, rowIdentity?: string) => {
    const request = start('batch-preview');
    setAutomaticBatch(applyReady);
    setReviewRowIdentity(rowIdentity ?? null);
    setBatchPreview({ kind: 'loading' }); setApplyJob({ kind: 'idle' }); setBatchOutcome({ kind: 'idle' });
    try {
      const preview = applyReady
        ? await financeImportMutationClient.preview(batchIdentity, request.controller.signal, undefined, true)
        : rowIdentity
          ? await financeImportMutationClient.preview(batchIdentity, request.controller.signal, selections, false, rowIdentity)
          : await financeImportMutationClient.preview(batchIdentity, request.controller.signal, selections);
      if (!current('batch-preview', request.sequence, request.controller)) return;
      setBatchPreview({ kind: 'ready', data: preview });
      if (applyReady && canApplyImportedBatch(preview)) {
        await applyImportedBatch(preview, true);
      } else {
        setReload(value => value + 1);
      }
    }
    catch (error) {
      if (current('batch-preview', request.sequence, request.controller)) {
        setBatchPreview({ kind: 'error', message: financeErrorMessage(error, rowIdentity
          ? '本筆補助出款預檢失敗，請重新查詢。' : '銀行交易檢查未完成，請重新按「匯入銀行交易明細」。', !rowIdentity) });
        setReload(value => value + 1);
      }
    }
  };

  const previewImportedBatch = (ingested: FinanceWorkbookIngestionReceipt) =>
    previewBankBatch(ingested.batch_identity, undefined, true);

  const applyImportedBatch = async (checked: FinanceImportBatchPreview, automatic = automaticBatch) => {
    if (!canApplyImportedBatch(checked)) return;
    if (financeApplyInFlight.current || applyJob.kind === 'loading' || batchOutcome.kind === 'loading') return;
    const scopedReview = !automatic && reviewRowIdentity !== null;
    const previewFingerprint = checked.preview_fingerprint;
    const previousCommand = financeApplyCommandByPreview.current.get(previewFingerprint);
    financeApplyInFlight.current = true;
    setApplyJob({ kind: 'loading' }); setBatchOutcome({ kind: 'idle' });
    try {
      const command = previousCommand
        ?? { idempotencyKey: `ui-finance-apply-${crypto.randomUUID()}`, correlationId: `ui-finance-apply-${crypto.randomUUID()}`, reason: applyReason.trim() };
      financeApplyCommandByPreview.current.set(previewFingerprint, command);
      const accepted = await financeImportMutationClient.apply(checked, command.reason, {
        idempotencyKey: command.idempotencyKey, correlationId: command.correlationId, ...(automatic && {automatic}),
        ...(!automatic && reviewRowIdentity && {reviewRowIdentity}),
      });
      setApplyJob({ kind: 'ready', data: accepted });
      await observeApplyOutcome(accepted.job_id, {
        batchIdentity: checked.batch_identity,
        previewFingerprint: checked.preview_fingerprint,
      });
    } catch (error) {
      if (
        scopedReview && !previousCommand && error instanceof FinanceImportQueryError && !error.retryable
        && error.status !== undefined && error.status >= 400 && error.status < 500 && error.status !== 408
      ) {
        financeApplyCommandByPreview.current.delete(previewFingerprint);
        setBatchPreview({ kind: 'error', message: error.message });
        setApplyJob({ kind: 'idle' });
      } else if (scopedReview) {
        const detail = error instanceof Error ? `${error.message} ` : '';
        setApplyJob({ kind: 'error', message: `${detail}核銷結果尚未確認，請使用原操作重新確認。` });
      } else {
        setApplyJob({ kind: 'error', message: financeErrorMessage(error, '匯入是否受理尚未確認。請按「以原操作確認匯入結果」。') });
        setReload(value => value + 1);
      }
    } finally {
      financeApplyInFlight.current = false;
    }
  };

  const observeApplyOutcome = async (
    jobId: string,
    expected?: { batchIdentity: string; previewFingerprint: string },
  ) => {
    const request = start('batch-outcome');
    setBatchOutcome({ kind: 'loading' });
    try {
      for (let attempt = 0; attempt < FINANCE_OUTCOME_POLL_LIMIT; attempt += 1) {
        const outcome = await financeImportMutationClient.queryBatchOutcome(jobId, request.controller.signal);
        if (!current('batch-outcome', request.sequence, request.controller)) return;
        if (outcome.status === 'succeeded' || outcome.status === 'failed' || outcome.status === 'cancelled') {
          if (
            outcome.status === 'succeeded'
            && (!outcome.receipt
              || (expected !== undefined && (
                outcome.receipt.batch_identity !== expected.batchIdentity
                || outcome.receipt.preview_fingerprint !== expected.previewFingerprint
              )))
          ) {
            setBatchOutcome({ kind: 'error', message: '查到的結果和原批次預覽不一致。請用本次匯入的結果查詢按鈕重查，避免重複提交。' });
            return;
          }
          if (expected && outcome.status !== 'succeeded') {
            financeApplyCommandByPreview.current.delete(expected.previewFingerprint);
          }
          if (reviewRowIdentity !== null && outcome.status !== 'succeeded') {
            setBatchPreview({ kind: 'error', message: outcome.status === 'cancelled' ? '本筆核銷作業已取消。' : '本筆核銷作業失敗。' });
          }
          if (outcome.status === 'succeeded') {
            setApplyReason('');
          }
          setBatchOutcome({ kind: 'ready', data: outcome });
          if (reviewRowIdentity === null || outcome.status === 'succeeded') setReload(value => value + 1);
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, FINANCE_OUTCOME_POLL_DELAY_MS));
      }
      if (current('batch-outcome', request.sequence, request.controller)) {
        setBatchOutcome({ kind: 'error', message: '系統尚未回報核銷結果。請稍後用本次操作的結果查詢按鈕重查，避免重複上傳。' });
        if (reviewRowIdentity === null) setReload(value => value + 1);
      }
    } catch (error) {
      if (current('batch-outcome', request.sequence, request.controller)) {
        setBatchOutcome({ kind: 'error', message: financeErrorMessage(error, '無法查詢匯入結果，請稍後再查。') });
        if (reviewRowIdentity === null) setReload(value => value + 1);
      }
    }
  };

  useUnsavedDraft(
    '銀行交易匯入',
    { '原因': applyReason },
    {
      baseline: { '原因': '' },
      enabled: activeTab === 'finance-import' && !caseDrawer && batchOutcome.kind !== 'ready',
      busy:
        unconfirmedIngestion !== null ||
        importBusy ||
        ingestion.kind === 'loading' ||
        batchPreview.kind === 'loading' ||
        applyJob.kind === 'loading' ||
        batchOutcome.kind === 'loading' ||
        (submittedFinanceCommand !== undefined && batchOutcome.kind !== 'ready'),
      discard: () => { setFinanceWorkbook(null); setBatchPreview({ kind: 'idle' }); setApplyReason(''); },
    }
  );

  const reviewedRow = bankReviewCurrent.kind === 'ready' ? bankReviewCurrent.data : null;
  const terminalReceiptCase = reviewedRow?.status === 'pending' ? reviewedRow.service_end_receipt_case_no : null;
  const reviewRoute = terminalReceiptCase ? { kind: 'service-end' as const }
    : reviewedRow ? bankReviewRoute(reviewedRow, bankReviewManual) : null;
  const manualReviewRoute = reviewedRow && bankReviewRoute(reviewedRow, true);
  const reconciliationTarget = reviewedRow?.reconciliation_target;
  const combinedStaffTarget = useMemo(() => {
    if (!reconciliationTarget?.staff_id || !reconciliationTarget.obligation_identities.length) return null;
    return { staffId: reconciliationTarget.staff_id, obligationIdentity: reconciliationTarget.obligation_identities[0],
      obligationIdentities: reconciliationTarget.obligation_identities };
  }, [reconciliationTarget]);
  const scopedBatchPosted = reviewedRow?.row_identity === reviewRowIdentity && batchOutcome.kind === 'ready'
    && batchOutcome.data.status === 'succeeded' && Boolean(batchOutcome.data.receipt?.reconciled_count);
  const postedSubsidyCaseNo = scopedBatchPosted && batchPreview.kind === 'ready'
    ? batchPreview.data.rows.find(item => item.row_identity === reviewRowIdentity)?.subsidy_preflight?.case_no : null;
  const linkedCaseNo = reviewRoute?.kind === 'case' ? reviewRoute.caseNo
    : postedSubsidyCaseNo ?? (reviewedRow?.cases.length === 1 ? reviewedRow.cases[0] : null);
  const refreshReviewedRow = () => {
    if (bankReview) void refreshBankReview(bankReview, bankReviewManual);
  };
  const closeCaseLabel = caseFromBankDetail ? '返回交易明細' : '關閉案件';
  const refreshInsideCase = Boolean(caseDrawer && !payableReview && !bankReview && !cancellationPosted);
  const refreshOpenAccountingButton = (
    <button type="button" className="finance-btn-secondary" disabled={openAccountingBusy}
      onClick={() => void refreshOpenAccounting()}>
      {openAccountingBusy ? '重新整理中…' : '↻ 重新整理未結清帳務'}
    </button>
  );
  const refreshOpenAccountingStatus = openAccountingNotice && (
    <div>
      <p role={openAccountingNotice.error ? 'alert' : 'status'}>{openAccountingNotice.message}</p>
      {openAccountingNotice.changes && <p>{openAccountingNotice.changes}</p>}
      {!!openAccountingNotice.blockedCases?.length && (
        <details>
          <summary>查看 {openAccountingNotice.blockedCases.length} 筆待核對案號</summary>
          <ul>
            {openAccountingNotice.blockedCases.map(caseNo => <li key={caseNo}>{caseNo}</li>)}
          </ul>
        </details>
      )}
      <button type="button" className="finance-btn-secondary" aria-label="關閉帳務重整提示"
        onClick={() => setOpenAccountingNotice(null)}>關閉</button>
    </div>
  );


  return (
    <div data-surface-id="finance.page">
      <ManagementPageHeader
        className="finance-page-header"
        title="帳務中心"
        description="查看案件帳務、銀行對帳、政府補助及每月帳務。"
      >
        <div className="finance-header-actions">
          {entry.fromWorkbench && entry.caseNo && (
            <a className="finance-case-return" href={`#order-workbench-v2?case=${encodeURIComponent(entry.caseNo)}`}>
              ← 返回案件處理
            </a>
          )}
          {!refreshInsideCase && refreshOpenAccountingButton}
        </div>
      </ManagementPageHeader>
      {!refreshInsideCase && refreshOpenAccountingStatus}

      <nav className="finance-tab-bar finance-primary-tabs" aria-label="帳務工作區">
        {([
          ['case-accounting', '案件帳務'],
          ['finance-import', '銀行對帳'],
          ['government-list', '政府補助清單'],
          ['monthly', '每月帳務'],
        ] as const).map(([id, label]) => (
          <button
            key={id}
            type="button"
            data-surface-id={`finance.tab.${id}`}
            className={activeTab === id ? 'active' : ''}
            aria-current={activeTab === id ? 'page' : undefined}
            onClick={() => requestLeave(() => setActiveTab(id))}
          >
            {label}
          </button>
        ))}
      </nav>

      {entry.receiptNotice && <PaymentReceiptNoticeWorkbench revision={reload} />}

      {activeTab === 'case-accounting' && (
        <>
          <FinanceCaseList revision={reload} initialSubTab={entry.hasExplicitSubTab ? entry.subTab : undefined} onCase={openCase} />
          <HistoricalPayableLookup revision={reload} month={monthlyRange?.start_month ?? taipeiDate().slice(0, 7)}
            onCase={item => {
              openCase(item.case_no);
              setPayableReview(item);
            }} />
        </>
      )}

      {activeTab === 'finance-import' && (
        <FinanceBankReconciliationWorkspace
          onCase={openCase}
          onCaseFromDetail={caseNo => { openCase(caseNo); setCaseFromBankDetail(true); }}
          revision={reload}
          ingestionNeedsLookup={unconfirmedIngestion !== null}
          onLookupIngestion={() => void lookupIngestion()}
          onResendIngestion={ingestionRecordMissing && unconfirmedIngestion && financeWorkbook
            ? () => void ingestWorkbook(unconfirmedIngestion)
            : undefined}
          financeWorkbook={financeWorkbook}
          onWorkbookChange={(file) => {
            controllers.current.get('batch-preview')?.abort();
            controllers.current.get('batch-outcome')?.abort();
            setFinanceWorkbook(file);
            setIngestion({ kind: 'idle' });
            setBatchPreview({ kind: 'idle' });
            setApplyJob({ kind: 'idle' });
            setBatchOutcome({ kind: 'idle' });
          }}
          applyReason={displayedApplyReason}
          onApplyReasonChange={setApplyReason}
          importBusy={importBusy}
          ingestion={ingestion}
          batchPreview={batchPreview}
          reviewRowIdentity={reviewRowIdentity}
          applyJob={applyJob}
          batchOutcome={batchOutcome}
          onIngest={() => void ingestWorkbook()}
          onReloadConflict={ingestion.kind === 'ready' && batchPreview.kind === 'error' && !submittedFinanceCommand
            ? () => void previewBankBatch(ingestion.data.batch_identity, undefined, false)
            : !unconfirmedIngestion ? () => setReload(value => value + 1) : undefined}
          onApply={(preview) => void applyImportedBatch(preview)}
          onObserveApplyOutcome={(jobId, expected) => void observeApplyOutcome(jobId, expected)}
          onReconcile={openBankReview}
          otherDrawerOpen={Boolean(bankReview || caseDrawer)}
          confirmedImportReceipt={confirmedImportReceipt}
          submittedFinanceCommand={submittedFinanceCommand}
        />
      )}

      {activeTab === 'government-list' && (
        <FinanceGovernmentSubsidyList revision={reload} onCase={openCase} />
      )}

      {activeTab === 'monthly' && (
        <FinanceMonthlyAccounting
          revision={reload}
          initialRange={monthlyRange}
          onRangeChange={next => {
            views.finance.selection.monthlyRange = next;
            setMonthlyRange(next);
          }}
          onCase={openCase}
        />
      )}

      {caseDrawer && (
        <Drawer
          isOpen
          title={caseDrawer + (caseClientName ? ' · ' + caseClientName : '')}
          ariaLabel={'案件帳務 · ' + caseDrawer}
          closeLabel={closeCaseLabel}
          size="xl"
          className="finance-accounting-drawer"
          onClose={closeCase}
          footer={<>
            {refreshInsideCase && refreshOpenAccountingButton}
            <button
              type="button"
              className="finance-btn-secondary"
              onClick={() => requestLeave(closeCase)}
            >
              {closeCaseLabel}
            </button>
          </>}
        >
          {refreshInsideCase && refreshOpenAccountingStatus}
          {payableReview && <HistoricalPayableEditor
            key={`${payableReview.case_no}:${payableReview.staff_id}:${payableReview.obligation_identity}`}
            item={payableReview} onSaved={() => setReload(value => value + 1)}
            recheckRequired={payableRecheckCases.has(payableReview.case_no)}
            onRecheckRequired={caseNo => setPayableRecheckCases(cases => new Set([...cases, caseNo]))}
          />}
          {cancellationPosted ? <section aria-label="取消結算核銷結果">
            <p role="status">已記錄本次核銷，請查看本案帳務確認最新餘額。</p>
            <button type="button" onClick={() => setCancellationPosted(false)}>查看本案帳務</button>
          </section> : <FinanceCaseAccounting
            key={payableReview ? `${caseDrawer}:${reload}` : caseDrawer}
            embedded
            initialCase={caseDrawer}
            revision={reload}
            onOpenGovernmentList={openGovernmentList}
            settlementFocus={caseDrawer === entry.caseNo &&
              (entry.settlementFocus === 'client_settlement' || entry.settlementFocus === 'staff_payout')
              ? entry.settlementFocus : undefined}
            reviewObligation={payableReview && (payableReview.balance_ntd ?? 0) > 0 ? payableReview.obligation_identity ?? undefined : undefined}
            onIdentity={(caseNo, name) => {
              if (caseNo === caseDrawer) setCaseClientName(name);
            }}
            onChanged={onCaseAccountingChanged}
          />}
        </Drawer>
      )}
      {bankReview && (
        <Drawer isOpen title={bankCaseView ? `案件帳務 · ${bankCaseView}` : '核對交易'}
          closeLabel="關閉核對交易" size="xl" className="finance-accounting-drawer"
          onClose={closeCase} closeDisabled={bankDrawerBusy}>
          {bankCaseView ? <>
            <div className="finance-reconciliation-return-banner">
              <span>{bankReview.reference}</span>
              <button type="button" className="finance-btn-secondary" onClick={() => requestLeave(() => {
                setBankCaseView(null);
                setBankReviewReturning(true);
                refreshReviewedRow();
              })}>返回核對交易</button>
            </div>
            <FinanceCaseAccounting key={bankCaseView} initialCase={bankCaseView} embedded
              onOpenGovernmentList={openGovernmentList}
              onChanged={onCaseAccountingChanged} />
          </> : <>
            {linkedCaseNo && <div className="finance-reconciliation-return-banner">
              <span>{bankReview.reference}</span>
              <button type="button" className="finance-btn-secondary" disabled={bankDrawerBusy}
                onClick={() => requestLeave(() => setBankCaseView(linkedCaseNo))}>開啟案件 {linkedCaseNo}</button>
            </div>}
            {reviewRoute?.kind !== 'case' && reviewRoute?.kind !== 'staff-combined' && <BankTransactionFacts row={scopedBatchPosted ? {...bankReview, status:'posted'} : bankReview} />}
            {bankReviewCurrent.kind === 'loading' && <p role="status">正在查詢原流水及最新核對款項…</p>}
            {bankReviewCurrent.kind === 'error' && <div role="alert" className="inline-alert-row">
              <span>{bankReviewCurrent.message}</span>
              <button type="button" className="finance-btn-secondary" onClick={refreshReviewedRow}>重新載入</button>
            </div>}
            {reviewedRow?.status === 'posted' && <p role="status">原流水已核銷，可在交易明細查閱記錄。</p>}
            {reviewedRow && reviewRoute?.kind === 'service-end' && terminalReceiptCase && <FinanceImportCorrectionForm key={`service-end:${reviewedRow.row_identity}`}
              rowIdentity={reviewedRow.row_identity} sourceLabel="永豐對帳單已驗證同案入款" staff={[]}
              initialCaseNo={terminalReceiptCase} serviceEndCaseNo={terminalReceiptCase} lockedObligations={[]}
              onPosted={bankReviewPosted} onBusyChange={setBankReviewBusy} />}
            {reviewedRow && reviewRoute?.kind === 'case' && <FinanceCaseAccounting key={`case-review:${reviewedRow.row_identity}:${reviewRoute.caseNo}`}
              embedded initialCase={reviewRoute.caseNo}
              onOpenGovernmentList={openGovernmentList}
              bankReconciliation={{ row: reviewedRow, onPosted: bankReviewPosted, onBusyChange: setBankReviewBusy,
                onViewCase: () => setBankCaseView(reviewRoute.caseNo), externalPurposeReview: true, previewRefundOnMount: bankReviewReturning }}
              onChanged={onCaseAccountingChanged} />}
            {reviewedRow && reviewRoute?.kind === 'staff-combined' && combinedStaffTarget && <StaffPayoutRemediationWorkbench
              key={reviewedRow.row_identity} target={combinedStaffTarget} financeImportRowId={reviewedRow.row_id}
              sourceBank="taishin" bankSource={reviewedRow} selectTaishinSubsidies confirmPreview onBusyChange={setBankReviewBusy}
              onPosted={caseNos => {
                for (const caseNo of caseNos) notifyCaseAccountingChanged(caseNo);
                refreshReviewedRow();
                setReload(value => value + 1);
              }} />}
            {reviewedRow && reviewRoute?.kind === 'government' && <SubsidyPeriodWorkbench key={`subsidy-period:${reviewedRow.row_identity}`}
              bankSource={{ id: reviewedRow.row_id, direction: reviewRoute.direction, amountNtd: reviewedRow.amount_ntd }}
              onOpenCase={caseNo => requestLeave(() => setBankCaseView(caseNo))}
              onPosted={bankReviewPosted} onBusyChange={setBankReviewBusy} />}
            {reviewedRow && reviewRoute?.kind === 'subsidy-batch' && <SubsidyBankReview row={reviewedRow}
              preview={reviewRowIdentity === reviewedRow.row_identity ? batchPreview : { kind: 'idle' }}
              job={applyJob} outcome={batchOutcome} submitted={submittedFinanceCommand !== undefined}
              busy={importBusy || bankRowActionBusy}
              onOpenCase={linkedCaseNo ? undefined : caseNo => requestLeave(() => setBankCaseView(caseNo))}
              onPreview={selections => void previewBankBatch(reviewRoute.batchIdentity, selections, false, reviewedRow.row_identity)}
              onApply={preview => void applyImportedBatch(preview)}
              onObserve={(jobId, expected) => void observeApplyOutcome(jobId, expected)} />}
            {!scopedBatchPosted && reviewedRow && reviewRoute?.kind === 'subsidy-batch' && isTaishinStaffSubsidy(reviewedRow)
              && reviewedRow.reconciliation_unavailable_reason && reviewedRow.staff_subsidy_manual_review_allowed !== true && <p>{bankReconciliationUnavailableReason(reviewedRow)}</p>}
            {!scopedBatchPosted && reviewedRow?.status === 'pending' && reviewRoute?.kind !== 'case' && reviewRoute?.kind !== 'staff-combined' && reviewedRow.staff_subsidy_manual_review_allowed === true
              && (manualReviewRoute?.kind === 'case' || manualReviewRoute?.kind === 'staff-combined') && isTaishinStaffSubsidy(reviewedRow) && (
              <button type="button" className="finance-btn-secondary" disabled={bankDrawerBusy}
                onClick={() => { clearScopedBankPreview(); setBankReviewManual(true); }}>{manualReviewRoute.kind === 'staff-combined' ? '選擇案件補助款核銷' : '單筆人工核對'}</button>
            )}
            {!scopedBatchPosted && reviewedRow?.status === 'pending' && reviewRoute?.kind === 'unavailable'
              && reviewedRow.reconciliation_unavailable_reason
              && (reviewedRow.disposition === 'blocked' || isBlockedTerminalReceipt(reviewedRow)
                || (!reviewedRow.pairing_candidates?.length && !reviewedRow.purpose_review?.candidates.length))
              && <p role="status">{bankReconciliationUnavailableReason(reviewedRow)}</p>}
            {!scopedBatchPosted && reviewedRow?.status === 'pending' && <BankTransactionReviewActions key={`bank-row-actions:${reviewedRow.row_identity}`} row={reviewedRow}
              offerPairing={reviewRoute?.kind !== 'case' && reviewRoute?.kind !== 'staff-combined' && reviewRoute?.kind !== 'service-end'
                && reviewedRow.disposition !== 'blocked' && !isBlockedTerminalReceipt(reviewedRow)}
              disabled={bankDrawerBusy} onBusyChange={setBankRowActionBusy}
              onPaired={() => { refreshReviewedRow(); setReload(value => value + 1); }}
              onExcluded={() => { closeCase(); setReload(value => value + 1); }} />}
          </>}
        </Drawer>
      )}
    </div>
  );
};

export default FinancePage;
