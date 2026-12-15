import { useEffect, useRef, useState } from 'react';
import { accountingPricingClient, pricingRequestError, type UnsettledAdjustment } from '../api/client_finance/accounting_pricing_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { useUnsavedChanges } from './UnsavedChanges';
import { useStaffIdentityLabels } from './StaffIdentityProvider';

function amount(value: number | bigint | null | undefined): string {
  return value == null ? '未取得' : `NT$ ${value.toLocaleString('zh-TW')}`;
}

function isProtectedClientRow(row: UnsettledAdjustment['client_rows'][number]): boolean {
  return row.action === 'protected'
    || (row.action === undefined && row.remaining_after_ntd == null && row.before_ntd !== row.after_ntd);
}

export type AdjustmentStatus = { status: UnsettledAdjustment['status']; reasonCode: string | null };

function adjustmentReason(code: string | null, status: UnsettledAdjustment['status']): string {
  if (code === 'protected_accounting_difference') {
    return '正式立帳與最新服務試算有差額，本頁不會自動改寫帳款。';
  }
  if (code === 'holiday_difference_pending') {
    return '國定假日計價變動，未結清帳款有待確認差額。';
  }
  if (code === 'protected_principal_requires_review') {
    return '差額涉及已有收付款或人工調整的本金。請先核對原帳；此處不會覆寫已介入款項。';
  }
  if (code === 'payroll_entitlement_mismatch') {
    return '排班與月嫂薪資立帳不同步。請核對整案月嫂的應付增減後，再確認更正。';
  }
  if (code === 'payroll_frozen_difference_requires_review') {
    return status === 'blocked'
      ? '本案月嫂明細皆已核銷或經人工鎖定，差額須另行核對，此處不可直接更正。'
      : '部分月嫂明細已核銷或經人工鎖定。這些明細的差額須另行核對，其他未核銷明細仍可更正。';
  }
  if (code === 'historical_payroll_source_requires_review') {
    return '歷史案件缺少可驗證的排班、採納或計價來源。請先到歷史案件帳務補齊來源，不會據此補建應付。';
  }
  if (code === 'payroll_backfill_original_obligation_conflict') {
    return '同一指派或月嫂已有需核對的應付或作廢紀錄。請先確認服務歸屬，避免重複建帳。';
  }
  if (code === 'payroll_completion_due_date_basis_missing') {
    return '這筆月嫂應付缺少正式付款日。請先核對服務完工與付款日期，不能直接補建應付。';
  }
  if (code === 'payroll_funding_requires_review') {
    return '差額涉及已有資金分配的月嫂分期。請先核對原分期與付款來源。';
  }
  const fallback = '目前無法套用帳務差額，請核對服務資料、正式收付款與人工調整紀錄。';
  return code ? pricingRequestError(new ApiHttpError(422, code, ''), fallback) : fallback;
}

function readError(error: unknown): string {
  const fallback = '無法讀取帳務更正狀態，請重新查詢。';
  return error instanceof ApiHttpError ? pricingRequestError(error, fallback) : fallback;
}

export function UnsettledAccountingAdjustment({ caseNo, revision, disabled, onBusyChange, onApplied, previewRequest = 0, onPayrollMismatch, onAdjustmentStatus }: {
  caseNo: string;
  revision: number;
  disabled: boolean;
  onBusyChange: (busy: boolean) => void;
  onApplied: () => void;
  previewRequest?: number;
  onPayrollMismatch?: (mismatch: boolean) => void;
  onAdjustmentStatus?: (status: AdjustmentStatus | undefined) => void;
}) {
  // The parent mounts a separate instance per case. Revision changes invalidate the preview.
  const staffIdentity = useStaffIdentityLabels();
  const [summary, setSummary] = useState<UnsettledAdjustment>();
  const [preview, setPreview] = useState<Extract<UnsettledAdjustment, { status: 'ready' }>>();
  const [reason, setReason] = useState('');
  const [reviewRequested, setReviewRequested] = useState(false);
  const [feedback, setFeedback] = useState('');
  const [success, setSuccess] = useState(false);
  const [busy, setBusy] = useState(false);
  const request = useRef<AbortController | null>(null);
  const applying = useRef(false);
  const applyKey = useRef<{ reason: string; key: string } | undefined>(undefined);
  const active = useRef(false);
  const region = useRef<HTMLElement>(null);
  const servedRequest = useRef(0);

  useUnsavedChanges('帳務更正', [], { busy });
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
      if (applying.current) onBusyChange(false);
    };
  }, [onBusyChange]);
  useEffect(() => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setSummary(undefined);
    setPreview(undefined);
    setReviewRequested(false);
    setReason('');
    setFeedback('');
    applyKey.current = undefined;
    setBusy(false);
    void accountingPricingClient.unsettledAdjustment(caseNo, controller.signal).then(result => {
      if (!controller.signal.aborted) setSummary(result);
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setFeedback(readError(error));
    });
    return () => request.current?.abort();
  }, [caseNo, revision]);

  async function readPreview(showConfirmation: boolean) {
    if (busy || disabled) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setReviewRequested(showConfirmation);
    setSuccess(false);
    setFeedback('');
    setPreview(undefined);
    setReason('');
    applyKey.current = undefined;
    try {
      const result = await accountingPricingClient.unsettledAdjustment(caseNo, controller.signal);
      if (controller.signal.aborted) return;
      setSummary(result);
      if (showConfirmation && result.status === 'ready') setPreview(result);
    } catch (error) {
      if (!controller.signal.aborted) setFeedback(readError(error));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  async function apply() {
    const note = reason.trim();
    if (applying.current || !preview || !note || disabled || busy) return;
    if (applyKey.current?.reason !== note) {
      applyKey.current = { reason: note, key: `case-unsettled-adjustment:${crypto.randomUUID()}` };
    }
    applying.current = true;
    setBusy(true);
    onBusyChange(true);
    setFeedback('');
    try {
      await accountingPricingClient.applyUnsettledAdjustment(caseNo, preview.preview_fingerprint, note, applyKey.current.key);
      if (!active.current) return;
      setPreview(undefined);
      setSuccess(true);
      onApplied();
    } catch (error) {
      if (!active.current) return;
      if (error instanceof ApiHttpError && (error.status === 409 || error.status === 422 || error.status === 403)) {
        setFeedback(error.code === 'unsettled_adjustment_stale'
          ? '帳務資料已變更，請重新預覽差額後再確認。'
          : error.status === 403 ? '目前帳號無權更正未結清帳務。' : adjustmentReason(error.code, 'blocked'));
        setPreview(undefined);
      } else {
        setFeedback('未收到帳務更正回執。請先核對最新帳務；以同一預覽及原因重試時不會重複套用。');
      }
    } finally {
      applying.current = false;
      if (active.current) {
        setBusy(false);
        onBusyChange(false);
      }
    }
  }

  useEffect(() => {
    const payrollMismatch = !!summary && summary.status !== 'not_needed' && (
      ['payroll_entitlement_mismatch', 'payroll_frozen_difference_requires_review', 'historical_payroll_source_requires_review', 'payroll_funding_requires_review'].includes(summary.reason_code ?? '')
      || summary.payroll_rows.some(row => row.action === 'create_missing' || row.before_ntd !== row.after_ntd)
    );
    onPayrollMismatch?.(payrollMismatch);
  }, [summary, onPayrollMismatch]);

  useEffect(() => {
    onAdjustmentStatus?.(summary && { status: summary.status, reasonCode: summary.reason_code });
  }, [summary, onAdjustmentStatus]);

  useEffect(() => {
    if (disabled || busy || previewRequest <= servedRequest.current) return;
    servedRequest.current = previewRequest;
    void readPreview(true);
  });

  useEffect(() => {
    if (reviewRequested && !busy && previewRequest > 0) {
      region.current?.focus({ preventScroll: true });
      region.current?.scrollIntoView?.({ block: 'nearest' });
    }
  }, [reviewRequested, busy, previewRequest]);

  const reviewed = preview ?? (reviewRequested && !busy && summary?.status === 'blocked' ? summary : undefined);
  if ((!summary || summary.status === 'not_needed') && !feedback && !success && !reviewRequested) return null;
  return <section className="finance-case-block" aria-label="未結清帳務差額" ref={region} tabIndex={-1}>
    <h3>未結清帳務差額</h3>
    {success && <p role="status">已確認帳務更正，正在讀取最新正式帳務。</p>}
    {summary && summary.status !== 'not_needed' && <p>{adjustmentReason(summary.reason_code, summary.status)}</p>}
    {feedback && <p role="alert">{feedback}</p>}
    {reviewRequested && !busy && summary?.status === 'not_needed' &&
      <p role="status">依目前正式排班與帳務來源，沒有可更正的差額。</p>}
    {summary?.status === 'ready' && !preview && <button type="button" className="finance-btn-secondary"
      disabled={disabled || busy} onClick={() => void readPreview(true)}>預覽帳務更正</button>}
    {summary?.status === 'blocked' && !reviewRequested && (summary.payroll_rows.length > 0 || summary.client_rows.length > 0) &&
      <button type="button" className="finance-btn-secondary" disabled={disabled || busy}
        onClick={() => void readPreview(true)}>查看帳務差額</button>}
    {!preview && summary?.status !== 'ready' && (feedback || summary?.status === 'blocked') &&
      <button type="button" className="finance-btn-secondary" disabled={disabled || busy}
        onClick={() => void readPreview(false)}>重新查詢差額</button>}
    {reviewed && <div aria-label="帳務更正預覽">
      <dl className="finance-compact-facts">
        <div><dt>客戶應繳本金（未扣補助）</dt><dd>原 {amount(reviewed.client_before_ntd)} → 試算 {amount(reviewed.client_after_ntd)}</dd></div>
        <div><dt>月嫂應付本金</dt><dd>原 {amount(reviewed.payroll_before_ntd)} → 試算 {amount(reviewed.payroll_after_ntd)}</dd></div>
        <div><dt>已入帳客戶實收</dt><dd>{amount(reviewed.client_paid_ntd)}</dd></div>
        <div><dt>已入帳月嫂實付</dt><dd>{amount(reviewed.payroll_paid_ntd)}</dd></div>
      </dl>
      {(reviewed.client_rows.length > 0 || reviewed.payroll_rows.length > 0) && <ul aria-label="逐筆帳務差額">
        {reviewed.client_rows.map(row => {
          const isProtected = isProtectedClientRow(row);
          return <li key={`client:${row.obligation_identity}`}>
            {row.payment_stage === 'deposit' ? '訂金' : row.payment_stage === 'first' ? '第一期' : row.payment_stage === 'second' ? '第二期' : '客戶期款'}：
            {isProtected && <strong>已有保護，原帳不覆寫；</strong>}
            本金 {amount(row.before_ntd)}{isProtected
              ? `（維持原帳，參考試算 ${amount(row.after_ntd)}）` : ` → ${amount(row.after_ntd)}`}；已入帳 {amount(row.paid_ntd)}；
            未結清 {isProtected
              ? `${row.remaining_before_ntd == null ? '待核對' : amount(row.remaining_before_ntd)}（維持原帳）`
              : `${amount(row.remaining_before_ntd)} → ${amount(row.remaining_after_ntd)}`}
          </li>;
        })}
        {reviewed.payroll_rows.map(row => <li key={`staff:${row.obligation_identity}:${row.assignment_id ?? row.staff_id}`}>
          {staffIdentity.label(row.staff_id)}：
          {(row.service_days != null || row.service_hours != null) &&
            <span>排班 {row.service_days ?? '未取得'} 天／{row.service_hours ?? '未取得'} 小時；</span>}
          {row.action === 'create_missing' && <strong>未建帳，預計新增；</strong>}
          {row.action === 'protected' && <strong>已有保護，原帳不覆寫；</strong>}
          {row.delta_ntd != null && <span>增減 {row.delta_ntd > 0 ? '+' : ''}{amount(row.delta_ntd)}；</span>}
          本金 {amount(row.before_ntd)} → {row.after_ntd == null ? '待核對' : amount(row.after_ntd)}；已入帳 {amount(row.paid_ntd)}；
          未結清 {amount(row.remaining_before_ntd)}{row.action === 'protected' && row.remaining_after_ntd == null
            ? '（維持原帳）' : ` → ${amount(row.remaining_after_ntd)}`}
        </li>)}
      </ul>}
      <p>{preview
        ? '僅更正符合條件的未結清帳款，原收付款紀錄不變。客戶扣除補助後的淨負擔以「客戶帳務」為準。'
        : '這些差額僅供核對，不能套用更正，原帳及收付款紀錄不變。'}</p>
      {preview && reviewed.client_rows.some(isProtectedClientRow) &&
        <p>部分客戶期款已核銷或受人工鎖定，將維持原帳，僅更正其餘未核銷期款。</p>}
      {preview && <>
      <label>帳務更正原因
        <input value={reason} maxLength={500} disabled={disabled || busy}
          onChange={event => setReason(event.target.value)} />
      </label>
      <button type="button" className="finance-btn-primary" disabled={disabled || busy || !reason.trim()}
        onClick={() => void apply()}>確認更正未結清帳務</button>
      <button type="button" className="finance-btn-secondary" disabled={busy}
        onClick={() => { setPreview(undefined); setReviewRequested(false); setReason(''); setFeedback(''); }}>取消預覽</button>
      </>}
    </div>}
  </section>;
}
