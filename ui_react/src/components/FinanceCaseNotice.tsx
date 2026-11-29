import {useEffect,useEffectEvent,useRef,useState} from 'react';
import {paymentOverdueReminderClient,type CasePaymentReminder} from '../api/line_order_groups/payment_overdue_reminder_client';
import {ApiHttpError} from '../api/shared/typed_errors';
import {useUnsavedChanges} from './UnsavedChanges';
import { LineNotificationTaskAlert, LineNotificationWorkAlert, LineScopedNotificationStatus } from './LineNotificationWorkStatus';

const statuses:Record<string,string>={pending:'排隊中',processing:'發送中',retryable_failed:'等待重試',sent:'已發送',failed:'發送失敗',permanent_failed:'發送失敗',cancelled:'已取消'};
const pendingStatuses = new Set(['pending', 'processing', 'retryable_failed']);
const readbackDelayMs = 2000;
const stageLabels = { deposit: '訂金', first: '第一期', second: '第二期' };
export const notificationTime=(value:string)=>new Date(value).toLocaleString('sv-SE',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
export function lastNotification(item:CasePaymentReminder|undefined){return item?.last_sent_at??null;}
function latestNotification(item: CasePaymentReminder) {
  return item.history.slice().sort((a, b) => b.requested_at.localeCompare(a.requested_at) || b.task_id - a.task_id)[0];
}
export function notificationStatus(item:CasePaymentReminder){const latest=latestNotification(item);return latest&&latest.status!=='sent'?(statuses[latest.status]??'結果待確認'):null;}
export type SubmittedNoticeTask = { id: number; priorSuccess: string | null };

export function FinanceCaseNotice({item,onBack,onChanged,onReadback,submittedTask,onSubmittedTaskChange}:{
 item:CasePaymentReminder;
 onBack:()=>void;
 onChanged:()=>void;
 onReadback:(notices:CasePaymentReminder[])=>void;
 submittedTask:SubmittedNoticeTask|null;
 onSubmittedTaskChange:(task:SubmittedNoticeTask|null)=>void;
}){
 const[busy,setBusy]=useState(false),[unknown,setUnknown]=useState(false),[error,setError]=useState('');
 const [readbackRequested, setReadbackRequested] = useState(false);
 const [readbackError, setReadbackError] = useState('');
 const original=useRef<{item:CasePaymentReminder;key:string}|null>(null);
 useUnsavedChanges('本期通知',[],{busy:busy||unknown});
 async function execute(source:CasePaymentReminder,key:string){
  setBusy(true);
  setError('');
  try {
   const receipt = await paymentOverdueReminderClient.sendCase(source,key);
   setUnknown(false);
   setReadbackError('');
   onSubmittedTaskChange({ id: receipt.task_id, priorSuccess: lastNotification(source) });
   onChanged();
  } catch(failure){const status=failure instanceof ApiHttpError?failure.status:0;const uncertain=status===0||status>=500||status===408;setUnknown(uncertain);setError(uncertain?'寄送工作結果未確認，請查回原次操作，勿重複建立。':status===409?'本期款項、收件對象或寄送工作已變動，請重新讀取後確認。':'通知暫時無法送出，請確認權限及客戶綁定。');}finally{setBusy(false);}
 }
 const last=lastNotification(item);
 const latest = latestNotification(item);
 const openTasks = item.history.filter(row => row.status !== 'sent');
 const activeTask = item.history.find(task => pendingStatuses.has(task.status));
 const trackedTaskId = submittedTask?.id ?? activeTask?.task_id;
 const queued = submittedTask !== null;
 const baseline = useEffectEvent(() => submittedTask ? submittedTask.priorSuccess : lastNotification(item));
 const applyReadback = useEffectEvent((notices: CasePaymentReminder[], taskId: number | undefined, priorSuccess: string | null) => {
  const stage = notices.find(notice => notice.payment_stage === item.payment_stage);
  const task = stage?.history.find(record => record.task_id === taskId);
  const success = lastNotification(stage);
  // The case query retains only the latest success time, without including sent tasks in the work list.
  const newSuccess = success !== null && (priorSuccess === null || Date.parse(success) > Date.parse(priorSuccess));
  if (!stage || (taskId !== undefined && !task && !newSuccess)) {
   setReadbackError('目前無法確認原寄送工作的結果，請重新查詢寄送狀態。');
   return false;
  }
  onReadback(notices);
  if (task && pendingStatuses.has(task.status)) return true;
  setReadbackRequested(false);
  if (submittedTask && submittedTask.id === taskId) {
   onSubmittedTaskChange(null);
  }
  if (taskId !== undefined || readbackRequested) onChanged();
  return false;
 });
 const {case_no: caseNo, payment_stage: stage} = item;
 useEffect(() => {
  if (readbackError || (trackedTaskId === undefined && !readbackRequested)) return;
  const controller = new AbortController();
  const priorSuccess = baseline();
  let timer: ReturnType<typeof setTimeout> | undefined;
  async function readback(): Promise<void> {
   try {
    const notices = await paymentOverdueReminderClient.case(caseNo, controller.signal);
    if (!controller.signal.aborted && applyReadback(notices, trackedTaskId, priorSuccess)) {
     timer = setTimeout(() => void readback(), readbackDelayMs);
    }
   } catch {
    if (!controller.signal.aborted) setReadbackError('暫時無法讀取最新寄送狀態，請重新查詢。');
   }
  }
  void readback();
  return () => {
   controller.abort();
   clearTimeout(timer);
  };
 }, [caseNo, stage, trackedTaskId, readbackRequested, readbackError]);
 function requestReadback(): void {
  setReadbackError('');
  setReadbackRequested(true);
 }
 const title = `${stageLabels[item.payment_stage]}繳款通知`;
 const canSend = item.can_send && (item.payment?.remaining_amount_ntd ?? 0) > 0
   && !activeTask && !readbackError && !readbackRequested;
 return <section className="finance-case-subview" aria-label="本期繳款通知">
   <h3 tabIndex={-1}>{title}</h3>
   <LineScopedNotificationStatus caseNo={item.case_no} revision={`${item.payment_stage}:${latest?.task_id ?? ''}:${latest?.status ?? ''}`}
     onCommitted={async () => requestReadback()} />
   <p>通知對象：{item.recipient_label}　原到期日：{item.payment?.due_date ?? '待確認'}　待收：{item.payment?.remaining_amount_ntd?.toLocaleString('zh-TW') ?? '待確認'} 元</p>
   {last && <p className="finance-notice-recent">最近已發送時間：{notificationTime(last)}。請到客戶的 LINE 聊天室確認內容，再決定是否再次提醒。</p>}
   <LineNotificationTaskAlert taskId={latest?.task_id} status={latest?.status} title={title}
     canRetry={canSend && !busy && !unknown && !queued} onCommitted={async () => requestReadback()} />
   {item.unavailable_reason && (latest && pendingStatuses.has(latest.status)
     ? <p role="status">{item.unavailable_reason}</p>
     : <LineNotificationWorkAlert title={item.unavailable_reason} />)}
   <section className="finance-notice-message" aria-label="本次通知內容">
     <h4>本次通知內容</h4>
     <p>{item.message ?? '通知來源待確認。'}</p>
   </section>
   <section aria-label="本期寄送工作">
     <h4>本期寄送工作</h4>
     {openTasks.map(row => <article className="finance-notice-history" key={row.task_id}>
       <strong>{statuses[row.status] ?? '結果待確認'}</strong>
       <small>建立時間 {notificationTime(row.requested_at)}</small>
       {row.actor && <small>{row.actor}</small>}
     </article>)}
     {!openTasks.length && <p>本期沒有待處理的寄送工作。</p>}
   </section>
   {queued && !readbackError && <p role="status">已建立通知工作，等待寄送結果。</p>}
   {readbackError && <p role="alert">{readbackError}</p>}
   {error && <p role="alert">{error}</p>}
   <div className="finance-row-actions">
     <button type="button" className="finance-btn-secondary" disabled={busy || unknown} onClick={onBack}>返回案件</button>
     <button type="button" className="finance-btn-primary" disabled={busy || unknown || queued || !canSend} onClick={() => {
       const pending = { item, key: crypto.randomUUID() };
       original.current = pending;
       void execute(pending.item, pending.key);
     }}>{busy ? '正在處理…' : queued ? '已建立寄送工作' : '發送通知'}</button>
     {unknown && <button type="button" disabled={busy} onClick={() => {
       const pending = original.current;
       if (pending) void execute(pending.item, pending.key);
     }}>確認原操作結果</button>}
     {(readbackError || (error && !unknown)) && <button type="button" disabled={busy} onClick={requestReadback}>重新讀取通知</button>}
   </div>
 </section>;
}
