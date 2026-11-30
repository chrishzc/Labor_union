import { useEffect, useRef, useState, type ReactNode } from 'react';
import { z } from 'zod';
import { sessionClient } from '../api/auth/session_client';
import { NOTIFICATION_TASKS_CHANGED, notificationOptions } from '../api/line_notifications/notification_tasks_client';
import { transport } from '../api/shared/transport';
import { ApiHttpError } from '../api/shared/typed_errors';
import { lineOrderGroupQueryClient } from '../api/line_order_groups/line_order_group_query_client';
import { LineOrderGroupQueryError } from '../api/line_order_groups/line_order_group_query_errors';
import { LineDeliveryTaskActions } from './LineDeliveryTaskActions';
import { LineNotificationFailureActions } from './LineNotificationFailureActions';
import './LineNotificationWorkStatus.css';

export function LineNotificationWorkAlert({ title, children }: {
  title: string;
  children?: ReactNode;
}) {
  return <aside className="line-notification-work-alert">
    <strong role="alert">{title}</strong>
    {children}
  </aside>;
}

export function OpeningGreetingGroupCheck({ caseNo, revision }: { caseNo: string; revision: number }) {
  const [result, setResult] = useState<{ caseNo: string; revision: number; state: 'unbound' | 'unavailable' } | null>(null);
  useEffect(() => {
    if (!sessionClient.getToken()) return;
    const controller = new AbortController();
    const blocked = (state: 'unbound' | 'unavailable') => {
      if (!controller.signal.aborted) setResult({ caseNo, revision, state });
    };
    void lineOrderGroupQueryClient.caseStatus(caseNo, { signal: controller.signal }).then(group => {
      if (group.status === 'unbound') {
        blocked('unbound');
      } else if (!controller.signal.aborted) {
        setResult(null);
      }
    }).catch(error => {
      if (error instanceof LineOrderGroupQueryError && (error.status === 403 || error.status === 401)) return;
      blocked('unavailable');
    });
    return () => controller.abort();
  }, [caseNo, revision]);
  if (!result || result.caseNo !== caseNo || result.revision !== revision) return null;
  if (result.state === 'unbound') return <aside className="line-notification-work-status" role="status">
    <strong>開工前請先綁定 LINE 案件群組</strong>
    在 LINE 案件群組輸入「綁定訂單」，再依提示輸入本案編號。
  </aside>;
  const query = new URLSearchParams({ tab: 'order_groups', group_q: caseNo, group_open: caseNo });
  return <LineNotificationWorkAlert title="目前無法確認本案 LINE 群組狀態">
    <a href={`#line-management?${query}`}>前往本案群組核對</a>
  </LineNotificationWorkAlert>;
}

export function LineNotificationTaskAlert({ taskId, status, title, canRetry = true, onCommitted }: {
  taskId?: number | null;
  status?: string | null;
  title: string;
  canRetry?: boolean;
  onCommitted: () => Promise<void>;
}) {
  if (status === 'pending' || status === 'processing') {
    return <p className="line-notification-work-waiting" role="status">
      {title}{status === 'pending' ? '已排入，等待寄送。' : '正在寄送。'}
    </p>;
  }
  if (status === 'uncertain' || status === 'outcome_unknown') {
    return <LineNotificationWorkAlert title={`${title}結果尚未確認`}>
      <button type="button" onClick={() => void onCommitted()}>重新查詢寄送狀態</button>
    </LineNotificationWorkAlert>;
  }
  if (status === 'retryable_failed') {
    return <p className="line-notification-work-waiting" role="status">{title}尚未送出，等待系統重試。</p>;
  }
  if (status !== 'failed' && status !== 'permanent_failed') return null;
  return <LineNotificationWorkAlert title={`${title}需要核對寄送結果`}>
    {taskId != null && canRetry && <LineDeliveryTaskActions key={taskId} id={taskId} surface="inline" onCommitted={onCommitted} />}
  </LineNotificationWorkAlert>;
}

const itemFields = { id: z.string(), title: z.string(), person: z.string() };
const workStatusPage = z.object({
  items: z.array(z.discriminatedUnion('source', [
    z.object({
      ...itemFields,
      source: z.literal('delivery'),
      reference_id: z.number().int().positive(),
      delivery_status: z.string(),
      unavailable_reason: z.string().nullable().optional(),
    }),
    z.object({
      ...itemFields,
      source: z.literal('notification_failure'),
      failure: z.object({ issue_key: z.string().regex(/^ci_[0-9a-f]{64}$/) }),
    }),
  ])),
  next_cursor: z.number().int().nonnegative().nullable(),
});

type WorkStatusPage = z.infer<typeof workStatusPage>;
const invitationReceipt = z.object({
  task_id: z.number().int().positive(),
  status: z.enum(['pending', 'processing', 'sent', 'retryable_failed', 'failed', 'cancelled']),
});

function GroupInvitationResend({ caseNo, taskId, onCommitted }: {
  caseNo: string;
  taskId: number;
  onCommitted: (message: string) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const locked = useRef(false);
  const user = sessionClient.getCurrentUser();
  if (!user?.is_root && !user?.capabilities.includes('line.order_group.bind')) return null;

  const resend = async () => {
    if (locked.current) return;
    locked.current = true;
    setBusy(true);
    setError('');
    try {
      const result = await transport.post<{ data: unknown }>(
        `/api/v1/line/order-groups/workspace/${encodeURIComponent(caseNo)}/invitations/${taskId}/resend`,
        {},
        notificationOptions(),
      );
      const receipt = invitationReceipt.parse(result.data);
      const messages = {
        pending: '群組邀請已重新排入寄送。',
        processing: '群組邀請正在寄送。',
        sent: '這筆重送的群組邀請已寄出。',
        retryable_failed: '群組邀請等待系統重試。',
        failed: '這筆重送的群組邀請寄送失敗。',
        cancelled: '這筆重送的群組邀請已取消。',
      };
      await onCommitted(messages[receipt.status]);
    } catch (failure) {
      setError(failure instanceof ApiHttpError && failure.status === 409
        ? '群組邀請、收件人或綁定已變更。請重新查詢群組資料。'
        : '尚未確認重送結果。再次查回會沿用本次操作。');
    } finally {
      locked.current = false;
      setBusy(false);
    }
  };

  return <>
    <button type="button" className="np-button primary" disabled={busy} onClick={() => void resend()}>
      {busy ? '正在處理…' : error ? '確認重送結果' : '重送這筆邀請'}
    </button>
    {error && <p role="alert">{error}</p>}
  </>;
}

type WorkNotificationSource =
  | 'line_order_group_invitation'
  | 'manual_client_cancellation_notice'
  | 'order_service_start_greeting'
  | 'service_start_schedule'
  | 'staff_web_expiry_reminder';

type WorkStatusScope =
  | { source: WorkNotificationSource; sourceIdentity: string; caseNo?: never }
  | { caseNo: string; source?: never; sourceIdentity?: never };

export function LineScopedNotificationStatus({ source, sourceIdentity, caseNo, revision, onCommitted }: WorkStatusScope & {
  revision?: number | string;
  onCommitted?: () => Promise<void>;
}) {
  const selectionKey = JSON.stringify([caseNo, source, sourceIdentity, revision]);
  const [generation, setGeneration] = useState(0);
  const [receipt, setReceipt] = useState<{ selection: string; message: string } | null>(null);
  const [position, setPosition] = useState<{ selection: string; cursors: number[] } | null>(null);
  const cursors = position?.selection === selectionKey ? position.cursors : [0];
  const cursor = cursors[cursors.length - 1];
  const requestKey = JSON.stringify([selectionKey, generation, cursor]);
  const [status, setStatus] = useState<
    | { request: string; page: WorkStatusPage }
    | { request: string; error: true }
    | null
  >(null);

  useEffect(() => {
    if (!sessionClient.getToken()) return;
    const controller = new AbortController();
    const refresh = () => {
      setPosition(null);
      setGeneration(previous => previous + 1);
    };
    window.addEventListener(NOTIFICATION_TASKS_CHANGED, refresh);
    void Promise.resolve().then(() => transport.get<{ data: unknown }>('/api/v1/line/notification-tasks/work-status', {
      ...notificationOptions(controller.signal),
      params: { case_no: caseNo, source_type: source, source_identity: sourceIdentity, cursor },
    })).then(raw => {
      if (!controller.signal.aborted) setStatus({ request: requestKey, page: workStatusPage.parse(raw.data) });
    }).catch(error => {
      if (controller.signal.aborted) return;
      const denied = error instanceof ApiHttpError && (error.status === 401 || error.status === 403);
      setStatus(denied ? null : { request: requestKey, error: true });
    });
    return () => {
      controller.abort();
      window.removeEventListener(NOTIFICATION_TASKS_CHANGED, refresh);
    };
  }, [caseNo, source, sourceIdentity, requestKey, cursor]);

  const receiptStatus = receipt?.selection === selectionKey && <p role="status">{receipt.message}</p>;
  if (status?.request !== requestKey) return receiptStatus || null;
  if ('error' in status) {
    return <LineNotificationWorkAlert title="目前無法讀取寄送狀態">
      <button type="button" onClick={() => setGeneration(previous => previous + 1)}>重新查詢寄送狀態</button>
    </LineNotificationWorkAlert>;
  }
  const refresh = async () => {
    setPosition(null);
    setGeneration(previous => previous + 1);
    await onCommitted?.();
  };
  const next = status.page.next_cursor;
  return <>
    {receiptStatus}
    {status.page.items.map(item => {
      const title = [item.title, item.person].filter(Boolean).join(' · ');
      if (item.source === 'notification_failure') {
        return <LineNotificationWorkAlert key={item.id} title={title}>
          <LineNotificationFailureActions issueKey={item.failure.issue_key} onCommitted={refresh} showRelatedTasks={false} />
        </LineNotificationWorkAlert>;
      }
      if (item.delivery_status === 'pending' || item.delivery_status === 'processing') {
        return <p key={item.id} role="status">{title}：{item.delivery_status === 'pending' ? '已排入，等待寄送' : '正在寄送'}。</p>;
      }
      if (item.delivery_status === 'uncertain' || item.delivery_status === 'outcome_unknown') {
        return <LineNotificationWorkAlert key={item.id} title={`${title}結果尚未確認`}>
          {item.unavailable_reason && <p>{item.unavailable_reason}</p>}
          <button type="button" onClick={() => void refresh()}>重新查詢寄送狀態</button>
        </LineNotificationWorkAlert>;
      }
      if (source === 'line_order_group_invitation' && sourceIdentity && item.delivery_status === 'failed') {
        return <LineNotificationWorkAlert key={item.id} title={`${title}寄送失敗`}>
          <GroupInvitationResend caseNo={sourceIdentity} taskId={item.reference_id} onCommitted={async message => {
            setReceipt({ selection: selectionKey, message });
            await refresh();
          }} />
        </LineNotificationWorkAlert>;
      }
      return <LineNotificationTaskAlert key={item.id} title={title} taskId={item.reference_id} status={item.delivery_status} onCommitted={refresh} />;
    })}
    {(cursors.length > 1 || (next !== null && next > cursor)) && <nav aria-label="寄送事項分頁">
      {cursors.length > 1 && <button type="button" onClick={() => setPosition({ selection: selectionKey, cursors: cursors.slice(0, -1) })}>上一頁寄送事項</button>}
      {next !== null && next > cursor && <button type="button" onClick={() => setPosition({ selection: selectionKey, cursors: [...cursors, next] })}>下一頁寄送事項</button>}
    </nav>}
  </>;
}
