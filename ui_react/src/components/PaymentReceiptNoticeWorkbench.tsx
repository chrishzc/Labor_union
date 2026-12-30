/**
 * File: PaymentReceiptNoticeWorkbench.tsx
 * Description: 提供各期帳款已入帳待辦檢視與「已於官方帳號發送／標記已通知」確認消除。
 */
import { useEffect,useRef,useState } from 'react';
import { createPortal } from 'react-dom';
import { paymentReceiptClient,type PaymentReceiptClient,type PaymentReceiptPage,type PaymentReceiptTodo,type ReceiptFocus } from '../api/line_order_groups/payment_receipt_notification_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { FeedbackBanner } from './ui/FeedbackBanner';
import './PaymentReceiptNoticeWorkbench.css';
const identity=(item:PaymentReceiptTodo)=>item.payment.payment_stage+':'+item.payment.settlement_identity;
const labels={deposit:'訂金',first:'第一期款',second:'第二期款'};
export function PaymentReceiptNoticeWorkbench({revision,expanded=false,client=paymentReceiptClient}:{revision:number;expanded?:boolean;client?:PaymentReceiptClient}){
  const [data,setData]=useState<PaymentReceiptPage|null>(null);const [page,setPage]=useState(1);const [reload,setReload]=useState(0);
  const [error,setError]=useState<{text:string;variant:'error'|'warning'}|null>(null);const [notice,setNotice]=useState('');const [busy,setBusy]=useState(false);
  const [opened,setOpened]=useState(false);const dialog=useRef<HTMLDialogElement>(null);const seen=useRef(new Set<string>());const sending=useRef(false);
  const [focus,setFocus]=useState<ReceiptFocus>(()=>{const query=new URLSearchParams(window.location.hash.split('?')[1]??'');const stage=query.get('receipt_stage');return {
    ...(query.get('case_no')?{case_no:query.get('case_no')!}:{}),...(['deposit','first','second'].includes(stage??'')?{payment_stage:stage as 'deposit'|'first'|'second'}:{}),
    ...(query.get('settlement_identity')?{settlement_identity:query.get('settlement_identity')!}:{})};});
  useEffect(()=>{const timer=window.setInterval(()=>setReload(value=>value+1),30000);return()=>window.clearInterval(timer);},[]);
  useEffect(()=>{const abort=new AbortController();void client.list(page,abort.signal,focus).then(value=>{
    if(abort.signal.aborted)return;setData(value);setError(null);
    if(value.items.some(item=>!seen.current.has(identity(item)))){value.items.forEach(item=>seen.current.add(identity(item)));setOpened(true);}
  }).catch(()=>{if(!abort.signal.aborted)setError({text:'入帳通知待辦暫時無法取得，請重新整理。',variant:'error'});});return()=>abort.abort();},[client,revision,page,reload,focus]);
  useEffect(()=>{const node=dialog.current;if(!node)return;if(opened&&!node.open)node.showModal();if(!opened&&node.open)node.close();},[opened]);
  async function send(item:PaymentReceiptTodo){
    if(sending.current)return;sending.current=true;setBusy(true);setError(null);setNotice('');
    try{await client.send(item);setNotice(`${item.payment.case_no} ${labels[item.payment.payment_stage]}入帳通知已標記為已於官方帳號發送，待辦已消除。`);setReload(value=>value+1);}
    catch(caught){if(caught instanceof ApiHttpError&&caught.status===409){setData(null);setReload(value=>value+1);setError({text:'帳款或寄送狀態已變更，請核對最新待辦。',variant:'warning'});}
      else if(caught instanceof ApiHttpError&&caught.status===403)setError({text:'目前帳號沒有標記入帳通知的權限。',variant:'error'});
      else setError({text:'標記結果尚未確認；再次點擊會確認同一筆操作，不重複建立。',variant:'warning'});}
    finally{sending.current=false;setBusy(false);}
  }
  const contents=<><p>帳款已正式核銷，請於 LINE 官方帳號聊天室使用預設訊息手動通知客戶後，點選下方按鈕消除待辦。稍後處理仍會保留待辦。</p>
    {Object.keys(focus).length>0&&<button type="button" disabled={busy} onClick={()=>{setFocus({});setPage(1);}}>查看全部入帳通知</button>}
    {error&&<FeedbackBanner variant={error.variant} role="alert">{error.text}</FeedbackBanner>}{notice&&<FeedbackBanner variant="success">{notice}</FeedbackBanner>}
    {data&&<><p>共 {data.total} 筆待確認。</p><div className="receipt-notice-scroll"><table className="finance-table"><thead><tr><th>案件／期別</th><th className="finance-num">入帳金額</th><th>操作</th></tr></thead><tbody>{data.items.map(item=><tr key={identity(item)}><td>{item.payment.case_no}<br/>{labels[item.payment.payment_stage]}</td><td className="finance-num">NT$ {item.payment.amount_ntd.toLocaleString('zh-TW')}</td><td><button type="button" disabled={busy||!item.can_send} onClick={()=>void send(item)}>已於官方帳號發送／標記已通知</button>{item.unavailable_reason&&<p>{item.unavailable_reason}</p>}</td></tr>)}</tbody></table></div>{!data.items.length&&<p>目前沒有待標記的入帳通知。</p>}
      {data.total>data.page_size&&<nav aria-label="入帳通知分頁"><button type="button" disabled={busy||page===1} onClick={()=>setPage(value=>value-1)}>上一頁</button><span>第 {page} 頁</span><button type="button" disabled={busy||page*data.page_size>=data.total} onClick={()=>setPage(value=>value+1)}>下一頁</button></nav>}</>}
    <button type="button" disabled={busy} onClick={()=>setReload(value=>value+1)}>重新整理入帳待辦</button></>;
  return <section className="receipt-notice-workspace" aria-label="入帳通知待辦">
    {expanded?<><h2>入帳通知待辦</h2>{!opened&&contents}</>:<><button type="button" onClick={()=>setOpened(true)}>入帳通知待辦{data?`（${data.total}）`:''}</button>{error&&!opened&&<FeedbackBanner variant={error.variant} role="alert">{error.text}</FeedbackBanner>}</>}
    {createPortal(<dialog ref={dialog} className="receipt-notice-dialog" aria-labelledby="receipt-notice-title" onCancel={event=>{event.preventDefault();if(!busy)setOpened(false);}}><h2 id="receipt-notice-title">帳款已入帳，請確認是否通知客戶</h2>{opened&&contents}<button type="button" disabled={busy} onClick={()=>setOpened(false)}>稍後處理，保留待辦</button></dialog>,document.body)}
  </section>;
}
