import { useEffect, useRef, useState } from 'react';
import {
  clientDueDateAdjustmentClient, ClientDueDateAdjustmentCommandSchema,
  type ClientDueDateAdjustmentCommand,
  type ClientDueDateAdjustmentQuery,
  type ClientDueDateAdjustmentReceipt,
} from '../api/client_finance/client_due_date_adjustment_client';
import { financeAccountingClient, type CaseAccounting } from '../api/finance_import/finance_accounting_client';
import { ApiDecodeError, ApiHttpError, formatApiMutationError, isDefinitiveApiMutationRejection } from '../api/shared/typed_errors';
import { useUnsavedChanges } from './UnsavedChanges';

type EditState = { busy: boolean; dirty: boolean };
type Submission = {
  command: ClientDueDateAdjustmentCommand;
  key: string;
  originalDueDate: string | null;
  receipt?: ClientDueDateAdjustmentReceipt;
};

type Props = {
  caseNo: string;
  identity: string;
  dueDate: string | null;
  serviceStartDate: string;
  revision: number;
  disabled: boolean;
  onEditState: (state: EditState) => void;
  onCommitted: (fresh: CaseAccounting) => void;
};

/** The owner query is the sole positive eligibility source, not net cash or UI status. */
export function ClientFirstDueDateAdjustment({
  caseNo, identity, dueDate, serviceStartDate, revision, disabled, onEditState, onCommitted,
}: Props) {
  const [query, setQuery] = useState<ClientDueDateAdjustmentQuery | null>(null);
  const [open, setOpen] = useState(false);
  const [selectedDate, setSelectedDate] = useState('');
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<Submission | null>(null);
  const [error, setError] = useState('');
  const dialog = useRef<HTMLDialogElement>(null);
  const opener = useRef<HTMLButtonElement>(null);
  const scope = useRef(0);
  const inFlight = useRef(false);
  useEffect(() => {
    const controller = new AbortController();
    const generation = ++scope.current;
    setQuery(null);
    void clientDueDateAdjustmentClient.query(caseNo, controller.signal).then(value => {
      if (!controller.signal.aborted && scope.current === generation) setQuery(value);
    }).catch(() => {
      // No owner-backed eligibility, no mutation affordance.
    });
    return () => { controller.abort(); scope.current += 1; };
  }, [caseNo, revision, dueDate, serviceStartDate]);

  const candidate = query?.candidates.find(item => item.obligation_identity === identity
    && item.obligation_type === 'first' && item.due_date === dueDate);
  const eligible = candidate != null && query?.case_no === caseNo
    && query.service_start_date === serviceStartDate && dueDate !== serviceStartDate;
  const unresolved = busy || pending !== null;
  const resetEditor = () => {
    if (unresolved) return;
    dialog.current?.close();
    setOpen(false);
    setError('');
    opener.current?.focus();
  };
  const guardRef = useUnsavedChanges('調整第一期款到期日',
    open ? [{ label: '第一期款到期日', before: dueDate ?? '待確認', after: selectedDate }] : [],
    { busy: unresolved, discard: resetEditor });
  useEffect(() => {
    onEditState({ busy: unresolved, dirty: open });
  }, [unresolved, open, onEditState]);
  useEffect(() => () => onEditState({ busy: false, dirty: false }), [onEditState]);
  useEffect(() => {
    if (open && dialog.current && !dialog.current.open) dialog.current.showModal();
  }, [open]);

  const readback = async (submission: Submission, generation: number) => {
    const receipt = submission.receipt;
    if (!receipt || receipt.old_due_date !== submission.originalDueDate) throw new ApiDecodeError('尚未取得與原日期相符的操作回執。');
    const [owner, accounting] = await Promise.all([
      clientDueDateAdjustmentClient.query(caseNo),
      financeAccountingClient.query(caseNo, undefined, 'no-store'),
    ]);
    if (scope.current !== generation) return;
    const row = accounting.client_items.find(item => item.identity === identity
      && item.payment_stage === 'first' && item.direction === 'receivable');
    if (owner.case_no !== caseNo || owner.account_version < receipt.resulting_account_version
      || accounting.case_no !== caseNo || row?.due_date !== receipt.new_due_date) {
      throw new ApiDecodeError('最新帳務與到期日調整回執不一致。');
    }
    setPending(null);
    setOpen(false);
    setQuery(owner);
    setError('');
    onCommitted(accounting);
  };

  const execute = async (submission: Submission) => {
    if (inFlight.current) return;
    const replaying = pending !== null;
    inFlight.current = true;
    const generation = scope.current;
    setBusy(true);
    setError('');
    setPending(submission);
    let saved = submission;
    try {
      if (!saved.receipt) {
        const receipt = await clientDueDateAdjustmentClient.apply(caseNo, saved.command, saved.key);
        if (scope.current !== generation) return;
        saved = { ...saved, receipt };
        setPending(saved);
      }
      await readback(saved, generation);
    } catch (cause) {
      if (scope.current !== generation) return;
      if (saved.receipt) {
        setError('已取得儲存回執，但尚未核對最新帳務。請重新讀取結果，不會再送出變更。');
      } else if (cause instanceof ApiHttpError && !cause.retryable
        && cause.code !== 'client_due_date_idempotency_conflict' && cause.code !== 'client_due_date_receipt_missing'
        && (isDefinitiveApiMutationRejection(cause) || (!replaying && [401, 403, 422].includes(cause.status)))
        && (!replaying || cause.status === 409 || cause.status === 404)) {
        setPending(null);
        setQuery(null);
        setError(formatApiMutationError(cause, { friendlyMessage: '本次調整未完成，資料可能已變更，請重新開啟案件確認。' })
          ?? '本次調整未完成，請重新開啟案件確認。');
      } else {
        setError('操作結果尚未確認。請以原操作確認結果，不會使用新的操作識別。');
      }
    } finally {
      inFlight.current = false;
      if (scope.current === generation) setBusy(false);
    }
  };

  if (!eligible && !open) return <>—</>;
  return <div className="finance-due-date-action" ref={guardRef}>
    {eligible && <><small className="finance-due-date-mismatch">與開工日 {serviceStartDate} 不同</small>
      <button ref={opener} type="button" className="finance-btn-link" disabled={disabled || open}
        onClick={() => {
          setSelectedDate(serviceStartDate);
          setReason('');
          setError('');
          setOpen(true);
        }}>調整到期日</button></>}
    {open && <dialog ref={dialog} className="finance-due-date-dialog" aria-label="調整第一期款到期日"
      onCancel={event => { event.preventDefault(); resetEditor(); }}>
      <form onSubmit={event => {
        event.preventDefault();
        if (!query || !eligible || disabled || unresolved || !selectedDate || selectedDate === dueDate || !reason.trim()) return;
        const command = ClientDueDateAdjustmentCommandSchema.safeParse({
          obligation_identity: identity, new_due_date: selectedDate,
          expected_account_version: query.account_version, reason: reason.trim(),
        });
        if (!command.success) {
          setError('請確認到期日與調整原因格式。');
          return;
        }
        void execute({
          command: command.data,
          key: `client-due-date-${crypto.randomUUID()}`, originalDueDate: dueDate,
        });
      }}>
        <h3>調整第一期款到期日</h3>
        <p>目前到期日：{dueDate ?? '待確認'}｜開工日：{serviceStartDate}</p>
        <p>僅變更本期到期日，不改金額、已入帳或其他期款。</p>
        <label>新到期日<input className="finance-input" type="date" required min="1000-01-01" max="9999-12-31" value={selectedDate}
          disabled={unresolved} onChange={event => setSelectedDate(event.target.value)}/></label>
        <label>調整原因<textarea required maxLength={500} value={reason}
          disabled={unresolved} onChange={event => setReason(event.target.value)}/></label>
        {error && <p role="alert">{error}</p>}
        <div className="finance-due-date-dialog-actions">
          <button type="button" className="finance-btn-secondary" onClick={resetEditor} disabled={unresolved}>取消</button>
          {pending ? <button type="button" className="finance-btn-primary" disabled={busy}
            onClick={() => void execute(pending)}>{pending.receipt ? '重新讀取結果' : '以原操作確認結果'}</button>
            : <button type="submit" className="finance-btn-primary"
              disabled={!eligible || disabled || !selectedDate || selectedDate === dueDate || !reason.trim() || busy}>儲存到期日</button>}
        </div>
      </form>
    </dialog>}
  </div>;
}
