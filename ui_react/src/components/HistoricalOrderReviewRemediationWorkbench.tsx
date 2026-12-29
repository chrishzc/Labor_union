import './FinanceRemediationForms.css';
import { useUnsavedDraft } from './UnsavedChanges';
/**
 * File: HistoricalOrderReviewRemediationWorkbench.tsx
 * Description: 歷史訂單 review 的單列更正工作台；先 Query、再 Preview、最後明確 Confirm／Apply。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  historicalReviewRemediationClient,
  HistoricalReviewRemediationWorkbookSnapshot,
  type HistoricalReviewRemediationApplyOptions,
  type HistoricalReviewRemediationClient,
} from '../api/orders/historical_review_remediation/client';
import { mapHistoricalReviewRemediationApplyError, mapHistoricalReviewRemediationError } from '../api/orders/historical_review_remediation/errors';
import type {
  HistoricalReviewApply,
  HistoricalReviewContext,
  HistoricalReviewIssue,
  HistoricalReviewPreview,
} from '../api/orders/historical_review_remediation/schemas';

export interface HistoricalOrderReviewRemediationWorkbenchProps {
  reviewIdentity: string;
  client?: HistoricalReviewRemediationClient;
  onResolved?: (result: HistoricalReviewApply) => void;
}

function commandId(prefix: string): string {
  if (typeof globalThis.crypto?.randomUUID === 'function') return `${prefix}-${globalThis.crypto.randomUUID()}`;
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

function errorMessage(error: unknown): string {
  const typed = mapHistoricalReviewRemediationError(error);
  if (typed.status === 401) return '登入狀態已失效，請重新登入後再操作。';
  if (typed.status === 403) return '目前帳號沒有處理歷史訂單欄位衝突的權限。';
  if (typed.status === 404) return '找不到這筆歷史訂單待確認案件，請返回清單重新查詢。';
  if (typed.status === 409) return '案件資料已變更，請重新查詢並再次儲存。';
  if (typed.status === 422) return '更正資料未通過檢核，請依欄位衝突修正後再儲存。';
  if (typed.retryable) return '結果尚未確認；請先重新查詢，再以相同操作安全重試。';
  return '歷史訂單欄位衝突目前無法完成，請稍後再試。';
}

function dispositionLabel(disposition: HistoricalReviewApply['disposition'] | HistoricalReviewPreview['outcome']): string {
  return disposition === 'corrected_source_adopted'
    ? '更正資料可採用'
    : '仍有欄位需要後續確認';
}

function renderIssues(issues: HistoricalReviewIssue[], title: string): React.ReactNode {
  return <div aria-label={title}>
    <h4>{title}</h4>
    {issues.length === 0 ? <p>沒有剩餘欄位衝突。</p> : <ul>
      {issues.map((issue) => <li key={`${issue.issue_code}:${issue.field_path}`}>
        <strong>{issue.field_label}</strong>
        <div>來源值：{issue.source_value || '（空白）'}｜目前值：{issue.current_value || '（空白）'}</div>
        <div>規則：{issue.rule}</div>
        <div>可採用值：{issue.allowed_values.length ? issue.allowed_values.join('、') : '依規則判定'}</div>
        <div>流程阻擋：{issue.process_blocker}</div>

      </li>)}
    </ul>}
  </div>;
}

export const HistoricalOrderReviewRemediationWorkbench: React.FC<HistoricalOrderReviewRemediationWorkbenchProps> = ({
  reviewIdentity,
  client = historicalReviewRemediationClient,
  onResolved,
}) => {
  const [context, setContext] = useState<HistoricalReviewContext | null>(null);
  const [preview, setPreview] = useState<HistoricalReviewPreview | null>(null);
  const [snapshot, setSnapshot] = useState<HistoricalReviewRemediationWorkbookSnapshot | null>(null);
  const [fileName, setFileName] = useState('');
  const [reason, setReason] = useState('');
  const [evidence, setEvidence] = useState('');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [queryError, setQueryError] = useState<string | null>(null);
  const [applyResult, setApplyResult] = useState<HistoricalReviewApply | null>(null);
  const [unknownOutcome, setUnknownOutcome] = useState(false);
  const [previewKey, setPreviewKey] = useState<string | null>(null);
  const requestSequence = useRef(0);
  const applyCommand = useRef<{ fingerprint: string; idempotencyKey: string; correlationId: string } | null>(null);

  const readOwner = useCallback(async (): Promise<HistoricalReviewContext | null> => {
    const sequence = ++requestSequence.current;
    setLoading(true);
    setQueryError(null);
    try {
      const next = await client.query(reviewIdentity);
      if (sequence !== requestSequence.current) return null;
      setContext(next);
      return next;
    } catch (caught) {
      if (sequence === requestSequence.current) setQueryError(errorMessage(caught));
      return null;
    } finally {
      if (sequence === requestSequence.current) setLoading(false);
    }
  }, [client, reviewIdentity]);

  useEffect(() => {
    void readOwner();
    return () => { requestSequence.current += 1; };
  }, [readOwner]);

  const inputKey = useMemo(() => JSON.stringify({
    reviewIdentity,
    fileDigest: snapshot?.sha256 ?? null,
    reason: reason.trim(),
    evidence: evidence.trim(),
    reviewVersion: context?.review_version ?? null,
    remediationVersion: context?.remediation_version ?? null,
  }), [context?.remediation_version, context?.review_version, evidence, reason, reviewIdentity, snapshot?.sha256]);
  const previewCurrent = preview !== null && previewKey === inputKey;
  const canPreview = !!context && !!snapshot && !!evidence.trim() && !busy;

  const invalidate = (change: () => void) => {
    change();
    setPreview(null);
    setPreviewKey(null);
    setApplyResult(null);
    setUnknownOutcome(false);
    setNotice(null);
    applyCommand.current = null;
  };

  const selectWorkbook = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    invalidate(() => { setSnapshot(null); setFileName(file?.name ?? ''); });
    if (!file) return;
    setBusy(true);
    setError(null);
    try {
      const next = await HistoricalReviewRemediationWorkbookSnapshot.fromFile(file);
      setSnapshot(next);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const previewAction = async () => {
    if (!canPreview || !context || !snapshot) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    setPreview(null);
    setPreviewKey(null);
    try {
      const next = await client.preview(snapshot, {
        prior_review_identity: context.review_identity,
        expected_review_version: context.review_version,
        expected_remediation_version: context.remediation_version,
        reason: reason.trim(),
        evidence: evidence.trim(),
      });
      setPreview(next);
      setPreviewKey(inputKey);
      await applyAction(next);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  const applyAction = async (checked: HistoricalReviewPreview | null = preview) => {
    const preview = checked;
    if (!preview || !snapshot) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    if (applyCommand.current?.fingerprint !== preview.preview_fingerprint) {
      applyCommand.current = {
        fingerprint: preview.preview_fingerprint,
        idempotencyKey: commandId('historical-review-remediation'),
        correlationId: commandId('historical-review-command'),
      };
    }
    const options: HistoricalReviewRemediationApplyOptions = {
      idempotencyKey: applyCommand.current.idempotencyKey,
      correlationId: applyCommand.current.correlationId,
    };
    try {
      const result = await client.apply(snapshot, {
        prior_review_identity: preview.prior_review_identity,
        expected_review_version: preview.review_version,
        expected_remediation_version: preview.remediation_version,
        preview_fingerprint: preview.preview_fingerprint,
        reason: reason.trim(),
        evidence: evidence.trim(),
      }, options);
      setApplyResult(result);
      setUnknownOutcome(false);
      setPreview(null);
      setPreviewKey(null);
        applyCommand.current = null;
      const fresh = await readOwner();
      if (fresh?.prior_alert_active === true) {
        setNotice('更正已提交；異常狀態仍在重新檢核，原警示會保留到回讀確認解除。');
      } else {
        setApplyResult({ ...result, prior_alert_active: false, readback: { ...result.readback, prior_alert_active: false } });
        onResolved?.(result);
        setNotice(result.replayed ? '已讀回原更正收據；原警示已解除。' : '更正已套用並經回讀確認原警示已解除。');
      }
    } catch (caught) {
      setUnknownOutcome(true);
      const fresh = await readOwner();
      if (fresh?.prior_alert_active === false) setNotice('結果已經回讀確認，原警示已解除。');
      else setError(errorMessage(mapHistoricalReviewRemediationApplyError(caught)));
    } finally {
      setBusy(false);
    }
  };

  const reconcileProjection = async () => {
    if (!applyResult || busy) return;
    setBusy(true);
    setError(null);
    const fresh = await readOwner();
    if (fresh?.prior_alert_active === false) {
      const resolved = {
        ...applyResult,
        prior_alert_active: false,
        readback: { ...applyResult.readback, prior_alert_active: false, remediation_version: fresh.remediation_version },
      };
      setApplyResult(resolved);
      setNotice('異常重新檢核完成，原警示已解除。');
      onResolved?.(resolved);
    } else {
      setNotice('異常仍在重新檢核；原始紀錄未確認解除前會繼續保留警示。');
    }
    setBusy(false);
  };
  useUnsavedDraft('歷史訂單覆核', { '檔案': fileName, '原因': reason, '佐證': evidence }, { busy: busy || unknownOutcome, enabled: !applyResult, baseline: { '檔案': '', '原因': '', '佐證': '' } });


  if (loading && !context) return <section className="finance-remediation-workbench" aria-label="歷史訂單覆核更正"><p>正在讀取歷史訂單覆核資料…</p></section>;
  if (queryError && !context) return <section className="finance-remediation-workbench" aria-label="歷史訂單覆核更正"><p role="alert">{queryError}</p><button className="finance-btn-secondary remediation-action" type="button" onClick={() => void readOwner()}>重新查詢</button></section>;
  if (!context) return null;

  return <section className="finance-remediation-workbench" aria-label="歷史訂單覆核更正" data-review-identity={context.review_identity}>
    <h3>歷史訂單欄位衝突更正</h3>
    <p>案件：{context.case_identity}</p>
    <p>完成條件：{context.completion_condition}</p>
    {renderIssues(context.issues, '目前欄位衝突')}
    <div aria-label="更正檔案要求">
      <h4>更正檔案要求</h4>
      <p>請上傳單列 .{context.workbook_contract.file_extension}，欄位需包含：{context.workbook_contract.required_columns.join('、')}。</p>
    </div>

    {applyResult ? <div role="status">
      <h4>{applyResult.prior_alert_active ? '更正已提交，等待異常重新檢核' : '原警示已解除'}</h4>
      <p>處理結果：{dispositionLabel(applyResult.disposition)}</p>

      {applyResult.prior_alert_active && renderIssues(
        applyResult.readback.remaining_issues,
        '原覆核尚未解除的欄位衝突',
      )}
      {applyResult.prior_alert_active && <button className="finance-btn-secondary remediation-action" type="button" onClick={() => void reconcileProjection()} disabled={busy}>重新檢核異常狀態</button>}
      {applyResult.successor ? <div>{renderIssues(applyResult.successor.issues, `後續覆核：${applyResult.successor.case_identity}`)}<p>請使用後續覆核的新修正入口。</p></div> : <p>後續流程可繼續推進；原覆核僅保留於歷史紀錄。</p>}
    </div> : <>
      <label>單列更正 .xlsx（必須符合上述契約）<input type="file" accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" onChange={(event) => void selectWorkbook(event)} disabled={busy || unknownOutcome} /></label>
      {fileName && <><p>已選檔案：{fileName}</p></>}
      <label>處理原因（選填）<textarea disabled={busy || unknownOutcome} value={reason} onChange={(event) => invalidate(() => setReason(event.target.value))} /></label>
      <label>佐證（必填，可填電話或紙本紀錄索引）<textarea disabled={busy || unknownOutcome} value={evidence} onChange={(event) => invalidate(() => setEvidence(event.target.value))} /></label>
      <div><button className="finance-btn-primary remediation-action" type="button" onClick={() => void previewAction()} disabled={!canPreview || unknownOutcome}>{busy ? '處理中…' : '儲存更正'}</button></div>
      {previewCurrent && preview && <div aria-label="更正處理結果">
        <h4>本次處理結果</h4>
        <p>預計處理：{dispositionLabel(preview.outcome)}</p>
        {renderIssues(preview.remaining_issues, '套用後剩餘欄位衝突')}

      </div>}
    </>}
    {unknownOutcome && <div role="alert"><p>套用結果尚未確認；原操作已保留，可先重新查詢再安全重試。</p><button className="finance-btn-secondary remediation-action" type="button" onClick={() => void readOwner()} disabled={busy}>重新查詢結果</button>{previewCurrent && <button className="finance-btn-primary remediation-action" type="button" onClick={() => void applyAction()} disabled={busy}>安全重試原操作</button>}</div>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{error}</p>}
    {queryError && <p role="alert">{queryError}</p>}
  </section>;
};

export default HistoricalOrderReviewRemediationWorkbench;
