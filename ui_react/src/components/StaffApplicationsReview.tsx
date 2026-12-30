import { useEffect, useId, useRef, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import {
  staffApplicationsClient, type StaffApplicationDecision, type StaffApplicationDetail, type StaffApplicationFilter,
  type StaffApplicationPage,
} from '../api/staff/staff_applications_client';
import {
  ApiHttpError, extractErrorMessage, formatApiMutationError, isDefinitiveApiMutationRejection,
} from '../api/shared/typed_errors';
import { useUnsavedChanges } from './UnsavedChanges';
import { FeedbackBanner } from './ui/FeedbackBanner';
import './StaffApplicationsReview.css';

const statusLabels = {
  pending: '待審核', approving: '核准處理中', approved: '已核准', rejected: '已拒絕', expired: '已到期',
};
const dateFormat = new Intl.DateTimeFormat('zh-TW', { timeZone: 'Asia/Taipei', dateStyle: 'medium', timeStyle: 'short' });
function submittedDate(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : dateFormat.format(date);
}

function Details({ title, fields }: { title: string; fields: Array<[string, ReactNode]> }) {
  return <section className="staff-application-fields"><h4>{title}</h4>
    <dl>{fields.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value || '未填寫'}</dd></div>)}</dl>
  </section>;
}

function ApplicationInformation({ detail }: { detail: StaffApplicationDetail }) {
  const [revealed, setRevealed] = useState(false);
  if (!detail.application) return <p>此申請的身分、聯絡與帳戶資料已清除。</p>;
  const { profile, bank, preferences } = detail.application;
  const holderMismatch = bank.account_holder.normalize('NFKC').trim() !== profile.name.normalize('NFKC').trim();
  return <>
    <Details title="基本身分與聯絡資料" fields={[
      ['姓名', profile.name], ['身分證／居留證字號', profile.identity_card], ['出生日期', profile.birthday],
      ['手機號碼', profile.phone], ['市話', profile.tel], ['分機', profile.tel_ext], ['Email', profile.email],
      ['縣市', profile.city], ['郵遞區號', profile.zip_code], ['詳細地址', profile.address], ['學歷', profile.education],
      ['緊急聯絡人姓名', profile.emergency_contact_name], ['緊急聯絡人電話', profile.emergency_contact_phone],
    ]} />
    <Details title="薪資收款帳戶" fields={[
      ['金融機構與分行代碼', bank.bank_code + bank.branch_code],
      ['銀行帳號', <span key="bank-account" className="staff-application-account">{revealed ? bank.account_no : detail.bank_account_masked ?? '已遮罩'}{' '}
        <button type="button" className="staff-secondary-btn" aria-pressed={revealed}
          onClick={() => setRevealed(current => !current)}>{revealed ? '隱藏完整帳號' : '顯示完整帳號'}</button></span>],
      ['帳戶戶名', bank.account_holder],
    ]} />
    {holderMismatch && <p role="status" className="staff-application-warning">帳戶戶名與申請人姓名不同，核准前請先人工比對。</p>}
    <Details title="接案條件與偏好" fields={[
      ['可服務區域', preferences.service_regions.join('、')],
      ['可承接時數', preferences.service_hours.map(hours => `${hours} 小時`).join('、')],
      ['偏好開始時間', preferences.preferred_start_times.join('、')],
      ['可承接天數範圍', preferences.min_days != null || preferences.max_days != null
        ? `${preferences.min_days ?? '不限'} ～ ${preferences.max_days ?? '不限'} 天` : null],
      ['週間排休方式', preferences.rest_schedule.join('、')], ['可承接胎數', preferences.baby_types.join('、')],
      ['特殊節日可接案意願', preferences.holiday_availability.join('、')], ['交通方式', preferences.transportation.join('、')],
      ['其他補充說明', preferences.notes],
    ]} />
  </>;
}

type Confirm = { type: 'approve'; union_no: string } | { type: 'reject'; reason: string };
type NumberCheck =
  | { kind: 'checking' | 'unknown'; value: string }
  | { kind: 'result'; value: string; available: boolean };

function ReviewDecision({
  detail, busy, onDecide, originalUnionNo,
}: {
  detail: StaffApplicationDetail;
  busy: boolean;
  onDecide: (decision: StaffApplicationDecision) => Promise<void>;
  originalUnionNo?: string;
}) {
  const recovering = detail.status === 'approving';
  const [unionNo, setUnionNo] = useState(recovering ? originalUnionNo ?? '' : detail.suggested_union_no ?? '');
  const [reason, setReason] = useState('');
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [check, setCheck] = useState<NumberCheck | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const headingId = useId();
  const unionNoValue = unionNo.trim();
  const currentCheck = check?.value === unionNoValue ? check : null;
  const duplicate = currentCheck?.kind === 'result' && !currentCheck.available;
  useEffect(() => {
    if (!unionNoValue || recovering) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setCheck({ kind: 'checking', value: unionNoValue });
      try {
        const result = await staffApplicationsClient.unionNumberAvailability(unionNoValue, controller.signal);
        if (!controller.signal.aborted) {
          setCheck({ kind: 'result', value: unionNoValue, available: result.available });
        }
      } catch {
        if (!controller.signal.aborted) setCheck({ kind: 'unknown', value: unionNoValue });
      }
    }, 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [recovering, unionNoValue]);

  useEffect(() => {
    if (!confirm || !dialog.current) return;
    if (typeof dialog.current.showModal === 'function') dialog.current.showModal();
    else dialog.current.setAttribute('open', '');
  }, [confirm]);

  function approve(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!busy && unionNoValue && !duplicate) setConfirm({ type: 'approve', union_no: unionNoValue });
  }
  async function confirmDecision() {
    if (!confirm || busy) return;
    const decision = { ...confirm, expected_version: detail.version };
    setConfirm(null);
    await onDecide(decision);
  }
  return <section className="staff-application-decision">
    <h4>審核操作</h4>
    <form onSubmit={approve}>
      <label className="staff-op-field">{recovering ? '原核准工會編號' : '工會編號'}<input required maxLength={50}
        disabled={busy} value={unionNo}
        aria-invalid={duplicate || undefined} onChange={event => setUnionNo(event.target.value)} /></label>
      {recovering && <FeedbackBanner variant="warning" role="status">前次核准尚待確認。請以當時輸入的同一工會編號核對並續辦，不要換號或重建名冊。</FeedbackBanner>}
      {!recovering && detail.suggested_union_no && <p>可用建議編號：{detail.suggested_union_no}</p>}
      {duplicate && <FeedbackBanner variant="error">此工會編號已使用，包含退役月嫂的編號，請改填其他編號。</FeedbackBanner>}
      {currentCheck?.kind === 'checking' && <FeedbackBanner variant="status">正在檢查工會編號…</FeedbackBanner>}
      {currentCheck?.kind === 'unknown' && <FeedbackBanner variant="warning" role="status">無法預查編號，核准時仍會由系統檢查。</FeedbackBanner>}
      <button type="submit" className="staff-primary-btn" disabled={busy || !unionNoValue || duplicate}>{recovering ? '核對並續辦原核准' : '核准申請'}</button>
    </form>
    {!recovering && <div>
      <label className="staff-op-field">拒絕原因<textarea disabled={busy} maxLength={500} value={reason}
        onChange={event => setReason(event.target.value)} /></label>
      <button type="button" className="staff-secondary-btn" disabled={busy || !reason.trim()}
        onClick={() => setConfirm({ type: 'reject', reason: reason.trim() })}>拒絕申請</button>
    </div>}
    {confirm && <dialog ref={dialog} aria-labelledby={headingId} onCancel={() => setConfirm(null)}>
      <h4 id={headingId}>{confirm.type === 'approve' ? '確認核准申請' : '確認拒絕申請'}</h4>
      <p>{confirm.type === 'approve'
        ? (recovering ? `以原工會編號 ${confirm.union_no} 續辦核准，不會重新建立已完成的名冊。` : `確認以工會編號 ${confirm.union_no} 建檔並綁定申請人的 LINE 帳號？`)
        : '確認拒絕申請？送出後將清除暫存的身分、聯絡與帳戶資料。'}</p>
      <div className="staff-op-actions">
        <button type="button" className="staff-secondary-btn" autoFocus onClick={() => setConfirm(null)}>返回編輯</button>
        <button type="button" className="staff-primary-btn" onClick={() => void confirmDecision()}>確認送出</button>
      </div>
    </dialog>}
  </section>;
}

export function StaffApplicationsReview({
  initialId, onPendingCount, onApproved,
}: { initialId: string | null; onPendingCount: (count: number) => void; onApproved: () => void }) {
  const [filter, setFilter] = useState<StaffApplicationFilter>('pending');
  const [selection, setSelection] = useState(initialId);
  const [page, setPage] = useState<StaffApplicationPage | null>(null);
  const [detail, setDetail] = useState<StaffApplicationDetail | null>(null);
  const [reload, setReload] = useState(0);
  const [listError, setListError] = useState('');
  const [detailError, setDetailError] = useState('');
  const [mutationError, setMutationError] = useState<{ text: string; tone: 'error' | 'warning' } | null>(null);
  const [success, setSuccess] = useState('');
  const [busy, setBusy] = useState(false);
  const writePending = useRef(false);
  const lastApproval = useRef<{ id: string; unionNo: string } | null>(null);
  const initialLink = useRef(initialId);
  const busyGuard = useUnsavedChanges('新月嫂申請審核', [], { busy });

  useEffect(() => {
    const controller = new AbortController();
    void staffApplicationsClient.list(filter, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setPage(result); onPendingCount(result.pending_count);
    }, error => {
      if (!controller.signal.aborted) setListError(extractErrorMessage(error));
    });
    return () => controller.abort();
  }, [filter, onPendingCount, reload]);

  useEffect(() => {
    if (!selection) return;
    const controller = new AbortController();
    void staffApplicationsClient.detail(selection, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setDetail(result);
      if (initialLink.current === result.id) {
        initialLink.current = null;
        if (result.status !== 'pending' && result.status !== 'approving') setFilter('processed');
      }
      if (lastApproval.current?.id === result.id && result.status === 'approved') {
        lastApproval.current = null;
        setSuccess('已讀回核准結果，月嫂名冊已完成建檔。');
        setFilter('processed');
        onApproved();
      }
    }, error => {
      if (!controller.signal.aborted) setDetailError(extractErrorMessage(error));
    });
    return () => controller.abort();
  }, [selection, reload, onApproved]);

  function refresh() {
    setPage(null); setDetail(null); setListError(''); setDetailError('');
    setReload(current => current + 1);
  }

  async function decide(command: StaffApplicationDecision) {
    if (!detail || detail.id !== selection || writePending.current) return;
    writePending.current = true; setBusy(true); setMutationError(null); setSuccess('');
    if (command.type === 'approve') lastApproval.current = { id: detail.id, unionNo: command.union_no };
    try {
      await staffApplicationsClient.decide(detail.id, command);
      setSuccess(command.type === 'approve' ? '已核准申請並完成月嫂建檔。' : '已拒絕申請。');
      setFilter('processed');
      if (command.type === 'approve') {
        lastApproval.current = null;
        onApproved();
      }
      refresh();
    } catch (error) {
      if (error instanceof ApiHttpError && error.status === 409) {
        setMutationError({ text: formatApiMutationError(error) ?? error.message, tone: 'error' });
        refresh();
      } else if (isDefinitiveApiMutationRejection(error)) {
        setMutationError({ text: formatApiMutationError(error) ?? extractErrorMessage(error), tone: 'error' });
      } else {
        setMutationError({ text: `${formatApiMutationError(error) ?? '無法確認審核結果。'}正在重新讀取，不會自動重送。`, tone: 'warning' });
        refresh();
      }
    } finally {
      writePending.current = false; setBusy(false);
    }
  }

  return <div ref={busyGuard} className="staff-applications-review">
    <div className="staff-application-list">
      <h3>新月嫂申請</h3>
      <div className="staff-filter-pills" aria-label="申請篩選">
        <button type="button" className="staff-filter-pill" aria-pressed={filter === 'pending'} disabled={busy}
          onClick={() => { if (filter !== 'pending') { setFilter('pending'); setPage(null); setListError(''); } }}>待審核</button>
        <button type="button" className="staff-filter-pill" aria-pressed={filter === 'processed'} disabled={busy}
          onClick={() => { if (filter !== 'processed') { setFilter('processed'); setPage(null); setListError(''); } }}>已處理</button>
      </div>
      {listError && <FeedbackBanner variant="error">{listError}</FeedbackBanner>}
      <button type="button" className="staff-secondary-btn" disabled={busy} onClick={refresh}>重新讀取申請</button>
      {!page && !listError && <FeedbackBanner variant="status">正在載入申請…</FeedbackBanner>}
      {page?.items.length === 0 && <p>{filter === 'pending' ? '目前沒有待審核申請。' : '目前沒有已處理申請。'}</p>}
      {page?.items.map(item => <button type="button" key={item.id} className="staff-application-item"
        aria-pressed={selection === item.id} disabled={busy} onClick={() => {
          if (selection !== item.id) {
            initialLink.current = null;
            setSelection(item.id); setDetail(null); setDetailError(''); setMutationError(null); setSuccess('');
          }
        }}>
        <strong>#{item.id} {item.name}</strong><span>{statusLabels[item.status]}</span>
        <small>{submittedDate(item.submitted_at)}{item.bank_account_masked ? `｜帳號 ${item.bank_account_masked}` : ''}</small>
      </button>)}
    </div>
    <div className="staff-application-detail" aria-busy={busy}>
      {mutationError && <FeedbackBanner variant={mutationError.tone} role="alert">{mutationError.text}</FeedbackBanner>}
      {success && <FeedbackBanner variant="success">{success}</FeedbackBanner>}
      {detailError && <FeedbackBanner variant="error">{detailError}</FeedbackBanner>}
      {!selection && <p>請從清單選擇一筆申請。</p>}
      {selection && !detail && !detailError && <FeedbackBanner variant="status">正在讀取申請詳情…</FeedbackBanner>}
      {detail && <>
        <h3>申請 #{detail.id}</h3>
        <p>{statusLabels[detail.status]}｜{submittedDate(detail.submitted_at)}</p>
        {detail.approved_union_no && <p>核准工會編號：{detail.approved_union_no}</p>}
        {detail.reason && <p>拒絕原因：{detail.reason}</p>}
        <ApplicationInformation key={`info:${detail.id}:${detail.version}`} detail={detail} />
        {((detail.status === 'pending' && detail.application) || detail.status === 'approving') &&
          <ReviewDecision key={`decision:${detail.id}:${detail.version}`} detail={detail} busy={busy} onDecide={decide}
            originalUnionNo={lastApproval.current?.id === detail.id ? lastApproval.current.unionNo : undefined} />}
      </>}
    </div>
  </div>;
}
