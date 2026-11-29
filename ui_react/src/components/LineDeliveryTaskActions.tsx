import { useEffect, useRef, useState } from 'react';
import { notificationOptions, notificationFailure } from '../api/line_notifications/notification_tasks_client';
import { transport } from '../api/shared/transport';
import { useUnsavedDraft } from './UnsavedChanges';
import './TaskOperation.css';
import { lineDeliveryQueryClient } from '../api/line_delivery/line_delivery_query_client';
import type { LineDeliveryDetail } from '../api/line_delivery/line_delivery_query_schemas';
import { LineNotificationFailureActions } from './LineNotificationFailureActions';
import { formatTaipeiDateTime } from '../shared/taipeiTime';
import { z } from 'zod';

const statusLabel=(status:string)=>({pending:'待寄送',processing:'寄送中',failed:'寄送失敗',retryable_failed:'等待重試',cancelled:'已取消',sent:'已送出'})[status]??status;
const sourceLabel=(source:string)=>({finance:'帳務通知',identity:'身分通知',identity_review:'身分審核',contract:'契約通知',order:'訂單通知',assignment:'排班通知',general_push:'一般通知',matching:'媒合通知',customer_service:'客服通知',group_invitation:'群組邀請',follow_schedule:'追蹤通知',system:'系統通知',webhook_reply:'訊息回覆',rich_menu:'選單設定',rich_menu_link:'選單綁定',rich_menu_unlink:'選單解除'})[source]??source;

const actionResultSchema = z.object({
  task_id: z.number().int().positive(),
  status: z.string(),
});

export function LineDeliveryTaskActions({id,onCommitted,surface='detail'}:{
  id:number;
  onCommitted:()=>Promise<void>;
  surface?:'detail'|'inline';
}) {
  const [view,setView]=useState<LineDeliveryDetail|null>(null);
  const [error,setError]=useState(''),[busy,setBusy]=useState(false),[reason,setReason]=useState('');
  const [review,setReview]=useState(false),[revision,setRevision]=useState(0);
  const intent=useRef<{action:'retry'|'cancel';key:string;reason:string}|null>(null);
  const locked=useRef(false);
  const [recoveryError,setRecoveryError]=useState('');
  const [notice,setNotice]=useState('');
  const storageKey=`line-delivery-close:${id}`;
  const retryStorageKey=`line-delivery-retry:${id}`;
  useEffect(()=>{
    try {
      const raw=sessionStorage.getItem(storageKey);
      if(raw){
        const saved=z.strictObject({task_id:z.number().int().positive(),action:z.literal('cancel'),key:z.string().uuid(),reason:z.string().min(1)}).parse(JSON.parse(raw));
        if(saved.task_id!==id)throw new Error('scope mismatch');
        intent.current={action:saved.action,key:saved.key,reason:saved.reason};setReason(saved.reason);setReview(true);
      } else {
        const savedRetry = sessionStorage.getItem(retryStorageKey);
        if (savedRetry) intent.current = { action: 'retry', key: z.string().uuid().parse(savedRetry), reason: '' };
      }
    }catch{setRecoveryError('前次寄送操作無法核對，請先確認原操作結果。');}
  },[id,retryStorageKey,storageKey]);
  useEffect(()=>{
    const abort=new AbortController();setView(null);setError('');
    void lineDeliveryQueryClient.detail(id,{signal:abort.signal})
      .then(value=>{if(!abort.signal.aborted)setView(value);})
      .catch(error=>{if(!abort.signal.aborted)setError(notificationFailure(error));});
    return()=>abort.abort();
  },[id,revision]);
  useUnsavedDraft('寄送工作',{reason},{busy});
  const canRetry = view?.task.status === 'failed' && view.retry_allowed !== false && view.handling.allowed_actions.includes('retry');
  const control=async(action:'retry'|'cancel')=>{
    const allowed = action === 'retry'
      ? canRetry || intent.current?.action === 'retry'
      : view?.handling.allowed_actions.some(item => item === 'cancel' || item === 'close') || intent.current?.action === 'cancel';
    if(locked.current || recoveryError || !allowed)return;
    if(action==='cancel' && !reason.trim()){setError('請填寫結清原因。');return;}
    if(intent.current && intent.current.action!==action){setError('前次操作結果尚未確認，請重新核對原操作。');return;}
    locked.current=true;setBusy(true);setError('');setNotice('');
    intent.current??={action,key:crypto.randomUUID(),reason:reason.trim()};
    try {
      if(action==='cancel')sessionStorage.setItem(storageKey,JSON.stringify({...intent.current,task_id:id}));
      else sessionStorage.setItem(retryStorageKey,intent.current.key);
      const raw = await transport.post<{data:unknown}>(`/api/v1/line/tasks/${id}/${action}`,{
        reason:intent.current.reason,idempotency_key:intent.current.key,correlation_id:intent.current.key,
      },notificationOptions());
      const result = actionResultSchema.parse(raw.data);
      if(result.task_id !== id || (action === 'cancel' && result.status !== 'cancelled')) throw new Error('scope mismatch');
      sessionStorage.removeItem(action === 'cancel' ? storageKey : retryStorageKey);
      intent.current=null;setReview(false);setReason('');
      setNotice(action === 'retry' ? '已受理重送，請核對最新寄送狀態。' : '已受理停止寄送。');
      setRevision(value=>value+1);
      await onCommitted();
    }catch(error){setError('尚未確認操作完成，請重新核對；重送會沿用原操作識別。'+notificationFailure(error));}
    finally{locked.current=false;setBusy(false);}
  };
  const handling=view?.handling;
  return <section aria-label="寄送工作處理"><h3>{view ? sourceLabel(view.task.source_type) : '核對寄送狀態'}</h3>
    {error && <p role="alert">{error}</p>}
    {recoveryError && <p role="alert">{recoveryError}</p>}
    {notice && <p role="status">{notice}</p>}
    {intent.current?.action==='cancel' && <button className="np-button" disabled={busy || !!recoveryError} onClick={()=>void control('cancel')}>核對前次結清結果</button>}
    {intent.current?.action==='retry' && !canRetry && <button className="np-button" disabled={busy || !!recoveryError} onClick={()=>void control('retry')}>核對前次重送結果</button>}
    <button className="np-button" disabled={busy} onClick={()=>setRevision(value=>value+1)}>重新核對寄送工作</button>
    {view && handling && <>
      {(!handling.blocked_reason || view.task.status !== 'failed') && <p role="status">{statusLabel(view.task.status)}</p>}
      {surface==='detail' && <p>已嘗試 {view.task.completed_attempts}／{view.task.max_attempts} 次</p>}
      {handling.blocked_reason && <p role="status">{handling.blocked_reason}</p>}
      {view.candidate_case_no && <a className="np-button primary" href={`#order-workbench-v2?case=${encodeURIComponent(view.candidate_case_no)}&work=matching`}>
        前往候選卡片核對寄送
      </a>}
      {view.task.status==='retryable_failed' && view.task.next_retry_at && <p>下次自動重試 {formatTaipeiDateTime(view.task.next_retry_at)}</p>}
      {canRetry && <button className="np-button primary" disabled={busy || !!recoveryError || intent.current?.action==='cancel'} onClick={()=>void control('retry')}>重送訊息</button>}
      {handling.target_kind==='notification_failure' && surface==='detail'
        ? <LineNotificationFailureActions issueKey={handling.target_identity} showRelatedTasks={false} onCommitted={async()=>{setRevision(value=>value+1);await onCommitted();}} />
        : handling.target_kind==='delivery_task' && handling.allowed_actions.some(action=>action==='cancel'||action==='close') && <>
          <button className="np-button" disabled={busy || !!recoveryError} onClick={()=>setReview(true)}>不再寄送／結清</button>
          {review && <div aria-label="結清範圍">
            <p>這項操作只會停止本筆通知後續寄送，並留下停止寄送的原因。</p>
            <label>結清原因<input value={reason} disabled={busy || intent.current!==null} onChange={event=>setReason(event.target.value)} /></label>
            <button className="np-button" disabled={busy || !reason.trim()} onClick={()=>void control('cancel')}>確認結清寄送工作</button>
          </div>}
        </>}
    </>}
  </section>;
}
