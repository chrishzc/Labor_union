import {useRef,useState} from 'react';
import {paymentOverdueReminderClient,type CasePaymentReminder} from '../api/line_order_groups/payment_overdue_reminder_client';
import {ApiHttpError} from '../api/shared/typed_errors';
import {useUnsavedChanges} from './UnsavedChanges';
import { LineNotificationTaskAlert, LineNotificationWorkAlert, LineScopedNotificationStatus } from './LineNotificationWorkStatus';

const statuses:Record<string,string>={pending:'排隊中',processing:'發送中',retryable_failed:'等待重試',sent:'已發送',failed:'發送失敗',permanent_failed:'發送失敗',cancelled:'已取消'};
const pendingStatuses = new Set(['pending', 'processing', 'retryable_failed']);
const stageLabels = { deposit: '訂金', first: '第一期', second: '第二期' };
export const notificationTime=(value:string)=>new Date(value).toLocaleString('sv-SE',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
export function lastNotification(item:CasePaymentReminder|undefined){return item?.history.filter(row=>row.status==='sent'&&row.sent_at).sort((a,b)=>b.sent_at!.localeCompare(a.sent_at!))[0]?.sent_at??null;}
function latestNotification(item: CasePaymentReminder) {
  return item.history.slice().sort((a, b) => b.requested_at.localeCompare(a.requested_at) || b.task_id - a.task_id)[0];
}
export function notificationStatus(item:CasePaymentReminder){const latest=latestNotification(item);return latest&&latest.status!=='sent'?(statuses[latest.status]??'結果待確認'):null;}
export function FinanceCaseNotice({item,onBack,onChanged}:{item:CasePaymentReminder;onBack:()=>void;onChanged:()=>void}){
 const[busy,setBusy]=useState(false),[unknown,setUnknown]=useState(false),[queued,setQueued]=useState(false),[error,setError]=useState('');
 const original=useRef<{item:CasePaymentReminder;key:string}|null>(null);
 useUnsavedChanges('本期通知',[],{busy:busy||unknown});
 async function execute(source:CasePaymentReminder,key:string){setBusy(true);setError('');try{await paymentOverdueReminderClient.sendCase(source,key);setUnknown(false);setQueued(true);onChanged();}catch(failure){const status=failure instanceof ApiHttpError?failure.status:0;const uncertain=status===0||status>=500||status===408;setUnknown(uncertain);setError(uncertain?'寄送工作結果未確認，請查回原次操作，勿重複建立。':status===409?'本期款項、收件對象或寄送工作已變動，請重新讀取後確認。':'通知暫時無法送出，請確認權限及客戶綁定。');}finally{setBusy(false);}}
 const last=lastNotification(item);
 const latest = latestNotification(item);
 const title = `${stageLabels[item.payment_stage]}繳款通知`;
 const canSend = item.can_send && (item.payment?.remaining_amount_ntd ?? 0) > 0
   && !item.history.some(task => pendingStatuses.has(task.status));
 return <section className="finance-case-subview" aria-label="本期繳款通知">
   <h3 tabIndex={-1}>{title}</h3>
   <LineScopedNotificationStatus caseNo={item.case_no} revision={`${item.payment_stage}:${latest?.task_id ?? ''}:${latest?.status ?? ''}`}
     onCommitted={async () => onChanged()} />
   <p>通知對象：{item.recipient_label}　原到期日：{item.payment?.due_date ?? '待確認'}　待收：{item.payment?.remaining_amount_ntd?.toLocaleString('zh-TW') ?? '待確認'} 元</p>
   {last && <p className="finance-notice-recent">最近已發送時間：{notificationTime(last)}；請先查看紀錄，確認是否需要再次提醒。</p>}
   <LineNotificationTaskAlert taskId={latest?.task_id} status={latest?.status} title={title}
     canRetry={canSend && !busy && !unknown && !queued} onCommitted={async () => onChanged()} />
   {item.unavailable_reason && (latest && pendingStatuses.has(latest.status)
     ? <p role="status">{item.unavailable_reason}</p>
     : <LineNotificationWorkAlert title={item.unavailable_reason} />)}
   <section className="finance-notice-message" aria-label="本次通知內容">
     <h4>本次通知內容</h4>
     <p>{item.message ?? '通知來源待確認。'}</p>
   </section>
   <section aria-label="本期通知紀錄">
     <h4>本期通知紀錄</h4>
     {item.history.length ? item.history.map(row => <article className="finance-notice-history" key={row.task_id}>
       <strong>{statuses[row.status] ?? '結果待確認'}</strong>
       <small>{row.status === 'sent' && row.sent_at ? '成功時間 ' + notificationTime(row.sent_at) : '建立時間 ' + notificationTime(row.requested_at)}</small>
       <p>{row.content ?? '原通知內容未保存。'}</p>
       {row.actor && <small>{row.actor}</small>}
     </article>) : <p>本期尚無通知紀錄。</p>}
   </section>
   {queued && <p role="status">已建立通知工作；仍須等待成功結果，不代表已發送。</p>}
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
     {error && !unknown && <button type="button" disabled={busy} onClick={onChanged}>重新讀取通知</button>}
   </div>
 </section>;
}
