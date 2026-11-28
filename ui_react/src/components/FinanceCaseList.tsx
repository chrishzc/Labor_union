/** Ongoing and all cases list; owner queries supply stages and accounting amounts. */
import { useEffect, useRef, useState } from 'react';
import './FinanceCaseAccounting.css';
import { loadAllOrderSummaries, ordersQueryClient } from '../api/orders/order_query_client';
import type { OrderSummaryItem } from '../api/orders/order_query_schemas';
import { loadAllCoreStageTimelines } from '../api/orders/load_all_core_stage_timelines';
import type { OrderCoreStageTimeline } from '../api/orders/order_core_stage_projection_schemas';
import { financeAccountingClient, type CaseAccounting } from '../api/finance_import/finance_accounting_client';
import { financeMoney } from './FinanceReceiptsWorkspace';
import { paymentOverdueReminderClient, type CasePaymentReminder } from '../api/line_order_groups/payment_overdue_reminder_client';
import { lastNotification, notificationTime, notificationStatus } from './FinanceCaseNotice';

type Row = { order: OrderSummaryItem; accounting?: CaseAccounting; notices?: CasePaymentReminder[]; timeline?: OrderCoreStageTimeline };
type Snapshot = { rows: Row[]; unknownScope: number };
type ListView =
  | { kind: 'loading'; rows: Row[]; total: number | null }
  | { kind: 'ready' | 'refreshing'; snapshot: Snapshot }
  | { kind: 'failed'; snapshot: Snapshot | null };
type Stage = 'deposit' | 'first' | 'second' | 'scheme';
const stageLabels = { deposit: '訂金', first: '第一期', second: '第二期', scheme: '設定補助退款方案' };
const money = (value: number | null | undefined) => value == null ? '待確認' : financeMoney(value);
function taipeiDate() {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
}
function hasEnteredDeposit(timeline: OrderCoreStageTimeline) {
  return (timeline.current_core_stage_ordinal ?? 0) >= 8 || (timeline.historical_current_owner_stage_ordinal ?? 0) >= 8 || timeline.core_stages[7]?.status === 'completed';
}
function dateStatus(row: Row, today: string) {
  if (row.accounting?.ongoing_completed) return '已結清';
  const progress = row.accounting?.collection_progress;
  if (!progress || !progress.sources_complete) return '來源待確認';
  if (progress.stage === 'scheme') return '待確認';
  if (!progress.due_date) return '日期待確認';
  return progress.due_date > today ? '未到期' : progress.due_date === today ? '今日到期' : '逾期';
}

export function FinanceCaseList({
  onCase,
  revision = 0,
  initialSubTab = 'ongoing',
}: {
  onCase: (caseNo: string, noticeStage?: 'deposit' | 'first' | 'second') => void;
  revision?: number;
  initialSubTab?: 'ongoing' | 'all';
}) {
  const [subTab, setSubTab] = useState<'ongoing' | 'all'>(initialSubTab);
  const [input, setInput] = useState('');
  const [query, setQuery] = useState('');
  const [view, setView] = useState<ListView>({ kind: 'loading', rows: [], total: null });
  const [stage, setStage] = useState('all');
  const [timing, setTiming] = useState('all');
  const [request, setRequest] = useState(0);
  const completed = useRef<{ query: string; snapshot: Snapshot } | null>(null);
  const rows = view.kind === 'loading' ? view.rows : view.snapshot?.rows ?? [];
  const loading = view.kind === 'loading' || view.kind === 'refreshing';
  const stale = view.kind === 'refreshing' || (view.kind === 'failed' && view.snapshot !== null);
  const unknownScope = view.kind === 'loading' ? 0 : view.snapshot?.unknownScope ?? 0;
  const today = taipeiDate();

  useEffect(() => {
    const previous = completed.current?.query === query ? completed.current.snapshot : null;
    if (!previous) completed.current = null;
    const controller = new AbortController();
    let frame: number | undefined;
    setView(previous ? { kind: 'refreshing', snapshot: previous } : { kind: 'loading', rows: [], total: null });
    void Promise.all([
      loadAllOrderSummaries(
        (params, options) => ordersQueryClient.getOrderSummaries(params, options),
        { page_size: 100, ...(query ? { query_text: query } : {}) },
        { signal: controller.signal }
      ),
      loadAllCoreStageTimelines({ lifecycle_scope: 'all', page_size: 200 }, { signal: controller.signal })
    ]).then(async ([page, timelines]) => {
      if (controller.signal.aborted) return;
      const byCase = new Map(timelines.items.map(item => [item.case_no, item]));
      const eligible = page.items;
      const unknownScope = page.items.filter(order => !byCase.has(order.case_no)).length;
      const collected: (Row | undefined)[] = new Array(eligible.length);
      const publishInitial = () => {
        if (previous || frame !== undefined || controller.signal.aborted) return;
        frame = window.requestAnimationFrame(() => {
          frame = undefined;
          if (!controller.signal.aborted) {
            setView({ kind: 'loading', rows: collected.filter((row): row is Row => row !== undefined), total: eligible.length });
          }
        });
      };
      publishInitial();
      let index = 0;
      await Promise.all(Array.from({ length: Math.min(4, eligible.length) }, async () => {
        while (index < eligible.length && !controller.signal.aborted) {
          const current = index++;
          const order = eligible[current];
          const timeline = byCase.get(order.case_no);
          const entered = timeline ? hasEnteredDeposit(timeline) : false;
          if (entered) {
            try {
              const [accounting, notices] = await Promise.allSettled([
                financeAccountingClient.query(order.case_no, controller.signal),
                paymentOverdueReminderClient.case(order.case_no, controller.signal)
              ]);
              collected[current] = {
                order,
                accounting: accounting.status === 'fulfilled' ? accounting.value : undefined,
                notices: notices.status === 'fulfilled' ? notices.value : undefined,
                timeline
              };
            } catch {
              collected[current] = { order, timeline };
            }
          } else {
            collected[current] = { order, timeline };
          }
          publishInitial();
        }
      }));
      if (!controller.signal.aborted) {
        if (frame !== undefined) window.cancelAnimationFrame(frame);
        const snapshot = { rows: collected.filter((row): row is Row => row !== undefined), unknownScope };
        completed.current = { query, snapshot };
        setView({ kind: 'ready', snapshot });
      }
    }).catch(() => {
      if (!controller.signal.aborted) {
        if (frame !== undefined) window.cancelAnimationFrame(frame);
        setView({ kind: 'failed', snapshot: previous });
      }
    });
    return () => {
      controller.abort();
      if (frame !== undefined) window.cancelAnimationFrame(frame);
    };
  }, [query, revision, request]);

  const matched = rows.filter(row => {
    const isCompleted = Boolean(row.accounting?.ongoing_completed);
    if (subTab === 'ongoing') {
      if (isCompleted) return false;
      const entered = row.timeline ? hasEnteredDeposit(row.timeline) : false;
      if (!entered) return false;
    }
    if (stage !== 'all' && row.accounting?.collection_progress?.stage !== stage) return false;
    if (timing !== 'all') {
      if (isCompleted) return false;
      const state = dateStatus(row, today);
      if (timing === 'future' ? state !== '未到期' : state === '未到期') return false;
    }
    return true;
  });
  const shown = matched;

  return (
    <section className="case-accounting finance-ongoing-list" aria-label={subTab === 'ongoing' ? '進行中案件清單' : '所有案件清單'}>
      <div className="finance-case-subtabs" role="tablist" aria-label="案件帳務分類">
        <button
          type="button"
          role="tab"
          id="tab-ongoing-cases"
          aria-selected={subTab === 'ongoing'}
          className={`finance-case-subtab ${subTab === 'ongoing' ? 'active' : ''}`}
          onClick={() => setSubTab('ongoing')}
        >
          進行中案件
        </button>
        <button
          type="button"
          role="tab"
          id="tab-all-cases"
          aria-selected={subTab === 'all'}
          className={`finance-case-subtab ${subTab === 'all' ? 'active' : ''}`}
          onClick={() => setSubTab('all')}
        >
          所有案件
        </button>
      </div>

      <form
        className="case-accounting-card case-accounting-search finance-ongoing-toolbar"
        onSubmit={event => {
          event.preventDefault();
          setQuery(input.trim());
          setRequest(value => value + 1);
        }}
      >
        <label>
          搜尋案件或對象
          <input
            data-ongoing-focus
            value={input}
            onChange={event => setInput(event.target.value)}
            placeholder="案件編號、客戶或月嫂"
            maxLength={50}
          />
        </label>
        <label>
          目前階段
          <select aria-label="目前階段" value={stage} onChange={event => setStage(event.target.value)}>
            <option value="all">全部階段</option>
            {Object.entries(stageLabels).map(([key, label], index) => (
              <option key={key} value={key}>{index + 1}. {label}</option>
            ))}
          </select>
        </label>
        <label>
          時效篩選
          <select aria-label="時效篩選" value={timing} onChange={event => setTiming(event.target.value)}>
            <option value="all">全部狀態</option>
            <option value="action">目前待處理／待確認</option>
            <option value="future">款項未到期</option>
          </select>
        </label>
        <button className="finance-btn-primary" disabled={loading}>查詢案件</button>
        <div className="finance-ongoing-count" aria-busy={loading}>
          <strong>{loading ? '—' : matched.length}</strong> 案
          <small>查核日 {today}（台灣時間）</small>
        </div>
      </form>

      {loading && <p role="status">{stale ? '正在更新案件與正式帳務，目前顯示上次完整結果，資料尚未更新。' : '正在讀取案件與正式帳務，結果尚未齊全，已讀取的案件可先查閱。'}</p>}
      {view.kind === 'failed' && <p role="alert">暫時無法讀取案件帳務或案件進度。{stale ? '目前保留上次完整結果，資料尚未更新。' : ''}請按「查詢案件」重試。</p>}
      {!loading && unknownScope > 0 && (
        <p role="status">有 {unknownScope} 案暫時無法確認進度，未列入此清單。請到「待辦看板」核對案件進度。</p>
      )}

      {(view.kind !== 'failed' || view.snapshot !== null) && (
        <div
          className="finance-table-container"
          aria-busy={loading}
          tabIndex={0}
          role="region"
          aria-label={subTab === 'ongoing' ? '進行中案件六欄，可左右捲動' : '所有案件六欄，可左右捲動'}
        >
          <table className="finance-table finance-ongoing-table">
            <thead>
              <tr>
                <th>案件／客戶</th>
                <th>實際開始／結束日</th>
                <th>相關月嫂</th>
                <th className="finance-num">案件總額 T</th>
                <th>應操作／目前狀態</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {shown.map(row => {
                const { order, accounting: a } = row;
                const isCompleted = Boolean(a?.ongoing_completed);
                const progress = a?.collection_progress;
                const current = progress?.stage;
                const state = dateStatus(row, today);
                const notice = row.notices?.find(item => item.payment_stage === current);
                const last = lastNotification(notice);
                return (
                  <tr key={order.case_no} data-accounting-case={order.case_no}>
                    <td>
                      <button className="finance-btn-link" onClick={() => onCase(order.case_no)}>
                        {order.case_no}
                      </button>
                      <small>{order.client_name}</small>
                    </td>
                    <td>
                      <span>實際開始 {order.actual_start_date ?? '待確認'}</span>
                      <small>實際結束 {order.actual_end_date ?? '待確認'}</small>
                    </td>
                    <td>{order.staff_display_label ?? order.staff_name ?? '待確認'}</td>
                    <td className="finance-num">{money(a?.staff_receivable_ntd)}</td>
                    <td>
                      <div className="finance-ongoing-item">
                        <strong>
                          {isCompleted
                            ? '已結清'
                            : !progress
                            ? '帳務來源待確認'
                            : !progress.sources_complete
                            ? stageLabels[progress.stage] + '來源待確認'
                            : current === 'scheme'
                            ? '設定補助退款方案'
                            : '待收' + stageLabels[current as Stage]}
                        </strong>
                        <span
                          className={
                            'finance-ongoing-status ' +
                            (isCompleted ? 'completed' : state === '未到期' ? 'future' : state === '逾期' ? 'overdue' : '')
                          }
                        >
                          {isCompleted ? '已完成' : current === 'scheme' ? '未設定' : state}
                        </span>
                        {isCompleted ? (
                          <small>客戶款已齊 · 方案已設定</small>
                        ) : (
                          progress?.sources_complete && current !== 'scheme' && (
                            <>
                              <span>待收 {money(progress.remaining_ntd)}</span>
                              <small>{progress.due_date ? '原到期日 ' + progress.due_date : '到期日待確認'}</small>
                              {(progress.received_ntd ?? 0) > 0 && (
                                <small>部分已收 {money(progress.received_ntd)}</small>
                              )}
                              <small>
                                {last
                                  ? '已發送 ' + notificationTime(last)
                                  : notice
                                  ? '尚無成功通知紀錄'
                                  : '通知紀錄待確認'}
                                {notice && notificationStatus(notice) ? ' · ' + notificationStatus(notice) : ''}
                              </small>
                            </>
                          )
                        )}
                      </div>
                    </td>
                    <td>
                      <div className="finance-ongoing-actions">
                        <button className="finance-btn-secondary" onClick={() => onCase(order.case_no)}>
                          查看案件
                        </button>
                        {current&&current!=='scheme'&&progress?.sources_complete&&(progress.remaining_ntd??0)>0&&notice?.can_send&&(notice.payment?.remaining_amount_ntd??0)>0&&!notice.history.some(task=>['pending','processing','retryable_failed'].includes(task.status))&&<button className="finance-btn-primary" onClick={()=>onCase(order.case_no,current)}>發出提醒</button>}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {view.kind === 'ready' && !shown.length && (
            <p className="finance-state">
              {subTab === 'ongoing' ? '目前沒有符合條件的進行中案件。' : '目前沒有符合條件的案件。'}
            </p>
          )}
        </div>
      )}

      <div className="finance-row-actions">
        <span>{view.kind === 'loading'
          ? `結果尚未齊全，已讀取 ${rows.length} 案${view.total === null ? '' : `，共 ${view.total} 案待核對篩選`}。`
          : view.kind === 'failed' && !view.snapshot
          ? '案件尚未讀取完成。'
          : stale
          ? `上次完整結果符合篩選共 ${matched.length} 案，資料尚未更新。`
          : `搜尋範圍共 ${matched.length} 案；已顯示全部${subTab === 'ongoing' ? '進行中案件' : '案件'}`}</span>
      </div>
    </section>
  );
}
