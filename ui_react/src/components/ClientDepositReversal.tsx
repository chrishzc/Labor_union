import { useEffect, useRef, useState } from 'react';
import {
  clientDepositReversal, DepositReversalCommandSchema, DepositReversalSelectionSchema,
  type DepositReversalCandidates, type DepositReversalCommand, type DepositReversalPreview,
  type DepositReversalReceipt,
} from '../api/client_finance/client_deposit_reversal_client';
import { financeAccountingClient, type CaseAccounting } from '../api/finance_import/finance_accounting_client';
import { ApiDecodeError, ApiHttpError, formatApiMutationError, isDefinitiveApiMutationRejection } from '../api/shared/typed_errors';
import { financeMoney as money } from '../shared/finance_presentation';
import { useUnsavedChanges } from './UnsavedChanges';

type EditState = { busy: boolean; dirty: boolean };
type Props = {
  caseNo: string; revision: number; disabled: boolean;
  onEditState: (state: EditState) => void;
  onCommitted: (fresh: CaseAccounting) => void;
};
type Submission = { command: DepositReversalCommand; preview: DepositReversalPreview; key: string; receipt?: DepositReversalReceipt };

export function ClientDepositReversal(props: Props) {
  return <Editor key={props.caseNo} {...props}/>;
}

function Editor({ caseNo, revision, disabled, onEditState, onCommitted }: Props) {
  const [query, setQuery] = useState<DepositReversalCandidates | null>(null);
  const [reload, setReload] = useState(0);
  const [queryError, setQueryError] = useState('');
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState('');
  const [date, setDate] = useState('');
  const [reason, setReason] = useState('');
  const [preview, setPreview] = useState<DepositReversalPreview | null>(null);
  const [pending, setPending] = useState<Submission | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const opener = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const alive = useRef(false);
  const inFlight = useRef(false);
  const previewController = useRef<AbortController | null>(null);
  const readbackController = useRef<AbortController | null>(null);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; previewController.current?.abort(); readbackController.current?.abort(); };
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setQuery(null);
    setQueryError('');
    void clientDepositReversal.candidates(caseNo, controller.signal).then(value => {
      if (!controller.signal.aborted) setQuery(value);
    }).catch(cause => {
      if (controller.signal.aborted) return;
      if (cause instanceof ApiHttpError && [401, 403, 404].includes(cause.status)) return;
      if (cause instanceof ApiHttpError && cause.code === 'deposit_reversal_source_allocation_requires_review') {
        setQueryError('原訂金分攤資料需先核對，暫不可沖正。');
      } else {
        setQueryError('暫時無法讀取可沖正訂金，請重新查詢。');
      }
    });
    return () => controller.abort();
  }, [caseNo, revision, reload]);
  const selectedRow = query?.candidates.find(row => String(row.original_ledger_entry_id) === selected);
  const queryExists = Boolean(query?.candidates.length);
  const unresolved = busy || pending !== null;
  const close = () => {
    if (inFlight.current || unresolved) return;
    previewController.current?.abort();
    dialog.current?.close();
    setOpen(false);
    setError('');
    opener.current?.focus();
  };
  const guard = useUnsavedChanges('訂金沖正',
    open ? [{ label: '訂金沖正', before: '保留原收款', after: selected ? `沖正原收款 #${selected}` : '待選擇' }] : [],
    { busy: unresolved, discard: close });
  useEffect(() => { onEditState({ busy: unresolved, dirty: open }); }, [unresolved, open, onEditState]);
  useEffect(() => () => onEditState({ busy: false, dirty: false }), [onEditState]);
  useEffect(() => {
    if (open && !dialog.current?.open) dialog.current?.showModal();
  }, [open]);

  const showPreview = async () => {
    const input = DepositReversalSelectionSchema.safeParse({
      original_ledger_entry_id: selectedRow?.original_ledger_entry_id, reversal_occurred_on: date,
    });
    if (disabled || unresolved || inFlight.current || !input.success || !query || !selectedRow) return;
    const controller = new AbortController();
    previewController.current = controller;
    inFlight.current = true;
    setBusy(true);
    setError('');
    setPreview(null);
    try {
      const value = await clientDepositReversal.preview(caseNo, input.data, controller.signal);
      if (controller.signal.aborted || !alive.current) return;
      if (value.account_version !== query.account_version || value.candidate.reversal_amount_ntd !== selectedRow.amount_ntd
        || value.candidate.contracted_amount_ntd !== query.deposit_nominal_ntd
        || value.candidate.before_amount_due_ntd !== query.deposit_due_ntd) {
        setError('訂金資料已變更，請重新確認原收款並產生預覽。');
        setReload(value => value + 1);
        return;
      }
      setPreview(value);
    } catch (cause) {
      if (!controller.signal.aborted && alive.current) {
        setError(formatApiMutationError(cause) ?? '訂金沖正預覽失敗，請重新確認。');
        setReload(value => value + 1);
      }
    } finally {
      inFlight.current = false;
      if (alive.current) setBusy(false);
    }
  };

  const execute = async (submission: Submission) => {
    if (inFlight.current) return;
    const replaying = pending !== null;
    inFlight.current = true;
    setBusy(true);
    setError('');
    setPending(submission);
    let saved = submission;
    try {
      if (!saved.receipt) {
        const receipt = await clientDepositReversal.apply(caseNo, saved.command, saved.key);
        if (!alive.current) return;
        const expected = saved.preview.candidate;
        if (receipt.reversal_amount_ntd !== expected.reversal_amount_ntd
          || receipt.lifecycle_intent !== (expected.lifecycle_impact?.lifecycle_intent ?? null)
          || receipt.anomaly_code !== (expected.lifecycle_impact?.anomaly_code ?? null)) {
          throw new ApiDecodeError('訂金沖正金額或生命週期回執與預覽不一致。');
        }
        saved = { ...saved, receipt };
        setPending(saved);
      }
      readbackController.current?.abort();
      const controller = new AbortController();
      readbackController.current = controller;
      const [owner, accounting] = await Promise.all([
        clientDepositReversal.candidates(caseNo, controller.signal),
        financeAccountingClient.query(caseNo, controller.signal, 'no-store'),
      ]);
      if (!alive.current || controller.signal.aborted) return;
      const receipt = saved.receipt;
      const expected = saved.preview.candidate;
      if (!receipt || owner.case_no !== caseNo || owner.account_version === null || owner.account_version < receipt.account_version
        || owner.candidates.some(row => row.original_ledger_entry_id === receipt.original_ledger_entry_id)
        || accounting.case_no !== caseNo
        || (owner.account_version === receipt.account_version && (owner.deposit_nominal_ntd !== expected.contracted_amount_ntd
          || owner.deposit_due_ntd !== expected.after_amount_due_ntd || owner.deposit_received_ntd !== expected.after_net_received_ntd))) {
        throw new ApiDecodeError('沖正回執與最新訂金資料不一致。');
      }
      setQuery(owner);
      setPending(null);
      setPreview(null);
      setOpen(false);
      setSuccess(`已沖正原收款 #${receipt.original_ledger_entry_id}（${money(receipt.reversal_amount_ntd)}），並核對最新訂金帳務。`);
      onCommitted(accounting);
    } catch (cause) {
      if (!alive.current) return;
      if (saved.receipt) {
        setError('已取得沖正回執，但尚未核對最新帳務。請重新讀取結果，不會重送沖正。');
      } else if (!replaying && cause instanceof ApiHttpError && !cause.retryable
        && cause.code !== 'deposit_reversal_idempotency_conflict' && isDefinitiveApiMutationRejection(cause)) {
        setPending(null);
        setPreview(null);
        setError(formatApiMutationError(cause) ?? '沖正未完成，請重新確認原收款。');
        setReload(value => value + 1);
      } else {
        setError('沖正結果尚未確認。請以原操作確認結果，勿另行沖正。');
      }
    } finally {
      inFlight.current = false;
      if (alive.current) setBusy(false);
    }
  };

  const previewCurrent = preview !== null && preview.account_version === query?.account_version
    && preview.candidate.original_ledger_entry_id === selectedRow?.original_ledger_entry_id
    && preview.candidate.reversal_occurred_on === date;
  if (!open && !queryExists && !queryError && !success) return null;
  return <div ref={guard} className="finance-due-date-action">
    {queryExists && <button type="button" ref={opener} className="finance-btn-link" disabled={disabled || open}
      onClick={() => {
        setSelected('');
        setDate(new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date()));
        setReason(''); setPreview(null); setError(''); setSuccess(''); setOpen(true);
      }}>訂金逐筆沖正</button>}
    {queryError && <p role="status">{queryError} <button type="button" className="finance-btn-link"
      disabled={unresolved || disabled} onClick={() => setReload(value => value + 1)}>重新查詢</button></p>}
    {success && <p role="status">{success}</p>}
    {open && <dialog ref={dialog} className="finance-due-date-dialog finance-deposit-reversal-dialog" aria-label="訂金逐筆沖正"
      onCancel={event => { event.preventDefault(); close(); }}>
      <form onSubmit={event => {
        event.preventDefault();
        if (disabled || unresolved) return;
        if (!previewCurrent || !preview) { void showPreview(); return; }
        const command = DepositReversalCommandSchema.safeParse({
          original_ledger_entry_id: preview.candidate.original_ledger_entry_id,
          reversal_occurred_on: date, expected_account_version: preview.account_version,
          preview_fingerprint: preview.preview_fingerprint, reason,
        });
        if (!command.success) { setError('請輸入沖正原因並確認預覽。'); return; }
        void execute({ command: command.data, preview, key: `deposit-reversal-${crypto.randomUUID()}` });
      }}>
        <h3>訂金逐筆沖正</h3>
        <p>只沖正選定的原收款整筆金額。保留其他收款與訂金原應收；本操作不是退款匯款。</p>
        <p>訂金原應收 {money(query?.deposit_nominal_ntd)}｜已收 {money(query?.deposit_received_ntd)}｜待收 {money(query?.deposit_due_ntd)}</p>
        <label>選擇原收款<select className="finance-input" required value={selected} disabled={unresolved}
          onChange={event => { setSelected(event.target.value); setPreview(null); setError(''); }}>
          <option value="">請選擇</option>
          {query?.candidates.map(row => <option key={row.original_ledger_entry_id} value={row.original_ledger_entry_id}>
            {row.occurred_on}・{money(row.amount_ntd)}・#{row.original_ledger_entry_id}
          </option>)}
        </select></label>
        <label>沖正日期<input className="finance-input" type="date" required value={date} min="1000-01-01" max="9999-12-31" disabled={unresolved}
          onChange={event => { setDate(event.target.value); setPreview(null); setError(''); }}/></label>
        {previewCurrent && preview && <section aria-label="沖正預覽">
          <p>原收款 #{preview.candidate.original_ledger_entry_id}：沖正 {money(preview.candidate.reversal_amount_ntd)}</p>
          <p>待收 {money(preview.candidate.before_amount_due_ntd)} → {money(preview.candidate.after_amount_due_ntd)}</p>
          <p>沖正後保留已收 {money(preview.candidate.after_net_received_ntd)}；原應收 {money(preview.candidate.contracted_amount_ntd)} 不變。</p>
          {preview.candidate.lifecycle_impact && <p>{preview.candidate.lifecycle_impact.preserve_service_state
            ? '已開始或完成的服務狀態將保留；請依既有異常提示核對帳務。'
            : '訂金將由結清轉為未結清，後續開工須依既有條件重新確認。'}</p>}
          <label>沖正原因<textarea required maxLength={500} value={reason} disabled={unresolved}
            onChange={event => setReason(event.target.value)}/></label>
        </section>}
        {error && <p role="alert">{error}</p>}
        <div className="finance-due-date-dialog-actions">
          <button type="button" className="finance-btn-secondary" onClick={close} disabled={unresolved}>取消</button>
          {pending ? <button type="button" className="finance-btn-primary" disabled={busy}
            onClick={() => void execute(pending)}>{pending.receipt ? '重新讀取結果' : '以原操作確認結果'}</button>
            : <button className="finance-btn-primary" type="submit"
              disabled={disabled || unresolved || !selectedRow || !date || (previewCurrent && !reason.trim())}>
              {previewCurrent ? '確認沖正此筆' : '預覽沖正'}
            </button>}
        </div>
      </form>
    </dialog>}
  </div>;
}
