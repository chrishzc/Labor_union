import { useEffect, useState } from 'react';
import { ordersMutationClient } from '../api/orders/order_mutation_client';
import type { ServiceDateAdjustmentHistoryView } from '../api/orders/order_mutation_schemas';
import { useStaffIdentityLabels } from './StaffIdentityProvider';

type Entry = ServiceDateAdjustmentHistoryView['service_date_adjustment_history'][number];
type HistoryState =
  | { caseNo: string; kind: 'ready'; entries: Entry[] }
  | { caseNo: string; kind: 'failed' };

const actionLabels = { merge: '合併 4+4→8', split: '分裂 8→4+4', reverse: '復原' };
const localTime = new Intl.DateTimeFormat('zh-TW', {
  timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});

export function OrderServiceDateAdjustmentHistory({ caseNo }: { caseNo: string }) {
  const staff = useStaffIdentityLabels();
  const [state, setState] = useState<HistoryState | null>(null);
  const [retry, setRetry] = useState(0);
  const visible = state?.caseNo === caseNo ? state : null;

  useEffect(() => {
    const controller = new AbortController();
    void Promise.resolve().then(() => ordersMutationClient.getServiceDateAdjustmentHistory(caseNo, { signal: controller.signal }))
      .then(result => {
        if (!controller.signal.aborted) setState({ caseNo, kind: 'ready', entries: result.service_date_adjustment_history });
      }).catch(() => {
        if (!controller.signal.aborted) setState({ caseNo, kind: 'failed' });
      });
    return () => controller.abort();
  }, [caseNo, retry]);

  const listDays = (days: Entry['source']) => days.length
    ? days.map(day => `${day.service_date}（${day.service_hours === null ? '原時數未記錄' : `${day.service_hours}h`} · ${day.staff_id == null ? '月嫂未記錄' : staff.label(day.staff_id)}）`).join(' ＋ ')
    : '無日期紀錄';

  return <details className="service-adjustment-history" open={visible?.kind !== 'ready' || visible.entries.length === 0 || undefined}>
    <summary>歷史合併／分裂排班紀錄{visible?.kind === 'ready' && `（${visible.entries.length} 筆）`}</summary>
    {!visible && <p role="status">正在讀取合併／分裂排班紀錄…</p>}
    {visible?.kind === 'failed' && <p role="alert">無法讀取排班調整紀錄。 <button type="button" onClick={() => {
      setState(null);
      setRetry(value => value + 1);
    }}>重新讀取紀錄</button></p>}
    {visible?.kind === 'ready' && (visible.entries.length === 0 ? <p>本案無合併或分裂排班紀錄。</p> :
      <ol>{visible.entries.map(entry => <li key={entry.receipt_id}>
        <strong>{actionLabels[entry.operation]}</strong>
        <time dateTime={entry.created_at}>{localTime.format(new Date(entry.created_at))}</time>
        <span>操作者：{entry.actor}</span>
        <dl><dt>原服務日</dt><dd>{listDays(entry.source)}</dd>
          <dt>調整後</dt><dd>{listDays(entry.target)}</dd></dl>
      </li>)}</ol>)}
  </details>;
}
