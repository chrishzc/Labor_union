/** Ongoing and all cases list; owner queries supply stages and accounting amounts. */
import { useEffect, useId, useMemo, useRef, useState } from 'react';
import './FinanceCaseAccounting.css';
import { loadAllOrderSummaries, ordersQueryClient } from '../api/orders/order_query_client';
import type { OrderSummaryItem } from '../api/orders/order_query_schemas';
import { loadAllCoreStageTimelines } from '../api/orders/load_all_core_stage_timelines';
import type { OrderCoreStageTimeline } from '../api/orders/order_core_stage_projection_schemas';
import { financeAccountingClient, type CaseAccounting } from '../api/finance_import/finance_accounting_client';
import { financeMoney } from './FinanceReceiptsWorkspace';
import { paymentOverdueReminderClient, type CasePaymentReminder } from '../api/line_order_groups/payment_overdue_reminder_client';
import { lastNotification, notificationTime, notificationStatus } from './FinanceCaseNotice';

type Row = {
  order: OrderSummaryItem;
  notices?: CasePaymentReminder[];
  timeline?: OrderCoreStageTimeline;
  freshness: 'current' | 'stale';
} & (
  | { accountingRead: 'ready'; accounting: CaseAccounting }
  | { accountingRead: 'failed' | 'not_requested'; accounting?: never }
);
type CaseCursor = OrderSummaryItem['case_no'] | null;
const casePageSize = 20;
function compareCaseNos(left: string, right: string): number {
  return left.localeCompare(right) || (left < right ? -1 : left > right ? 1 : 0);
}
type Stage = 'deposit' | 'first' | 'second' | 'scheme';
const stageLabels = { deposit: '訂金', first: '第一期', second: '第二期', scheme: '設定補助退款方案' };
const money = (value: number | bigint | null | undefined) => value == null ? '待確認' : financeMoney(value);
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
  const [rows, setRows] = useState<Row[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [stage, setStage] = useState('all');
  const [timing, setTiming] = useState('all');
  const [request, setRequest] = useState(0);
  const [unknownScope, setUnknownScope] = useState(0);
  const [cursorHistory, setCursorHistory] = useState<CaseCursor[]>([null]);
  const scopeRef = useRef('');
  const staleDescriptionId = useId();
  const today = taipeiDate();

  useEffect(() => {
    if (scopeRef.current !== query) {
      scopeRef.current = query;
      setRows([]);
    } else {
      setRows(previous => previous.map(row => ({ ...row, freshness: 'stale' })));
    }
    const controller = new AbortController();
    setLoading(true);
    setError('');
    setUnknownScope(0);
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
      const reminderCaseNos = eligible.flatMap(order => {
        const timeline = byCase.get(order.case_no);
        return timeline && hasEnteredDeposit(timeline) ? [order.case_no] : [];
      });
      const reminderIndexes = new Map(eligible.map((order, index) => [order.case_no, index]));
      const reminderCases = new Set<string>();
      const reminderResultsByCase = new Map<string, CasePaymentReminder[]>();
      const reminderResultsReady = new Set<string>();
      const remindersPromise = reminderCaseNos.length
        ? paymentOverdueReminderClient.cases(reminderCaseNos, controller.signal)
        : Promise.resolve([] as Awaited<ReturnType<typeof paymentOverdueReminderClient.cases>>);
      setUnknownScope(page.items.filter(order => !byCase.has(order.case_no)).length);
      const collected: Array<Row | undefined> = new Array(eligible.length);
      let completed = 0;
      let nextPublication = 1;
      const publishCompletedRows = (): void => {
        if (controller.signal.aborted) return;
        const snapshot = collected.slice();
        const pendingReminderCases = new Set(reminderCases);
        const readyReminderCases = new Set(reminderResultsReady);
        setRows(previous => {
          if (controller.signal.aborted) return previous;
          const previousByCase = new Map(previous.map(row => [row.order.case_no, row]));
          return eligible.flatMap((order, current) => {
            if (pendingReminderCases.has(order.case_no) && !readyReminderCases.has(order.case_no)) {
              const stale = previousByCase.get(order.case_no);
              return stale ? [stale] : [];
            }
            const row = snapshot[current] ?? previousByCase.get(order.case_no);
            return row ? [row] : [];
          });
        });
      };
      const reminderCompletion = remindersPromise.then(results => {
        for (const caseNo of reminderCaseNos) reminderResultsReady.add(caseNo);
        for (const result of results) {
          if (result.status === 'success') reminderResultsByCase.set(result.case_no, result.notices);
          const current = reminderIndexes.get(result.case_no);
          if (current === undefined) continue;
          const row = collected[current];
          const notices = reminderResultsByCase.get(result.case_no);
          if (row && notices) collected[current] = { ...row, notices };
        }
        publishCompletedRows();
      }).catch(error => {
        if (controller.signal.aborted) throw error;
        for (const caseNo of reminderCaseNos) reminderResultsReady.add(caseNo);
        publishCompletedRows();
      });
      let index = 0;
      await Promise.all(Array.from({ length: Math.min(4, eligible.length) }, async () => {
        while (index < eligible.length && !controller.signal.aborted) {
          const current = index++;
          const order = eligible[current];
          const timeline = byCase.get(order.case_no);
          const entered = timeline ? hasEnteredDeposit(timeline) : false;
          if (entered) {
            try {
              const accounting = await financeAccountingClient.query(order.case_no, controller.signal);
              const progress = accounting.collection_progress;
              if (!accounting.ongoing_completed && progress?.sources_complete && progress.stage !== 'scheme') {
                reminderCases.add(order.case_no);
              }
              collected[current] = {
                order,
                accountingRead: 'ready',
                accounting,
                ...(reminderResultsByCase.has(order.case_no) ? { notices: reminderResultsByCase.get(order.case_no) } : {}),
                timeline,
                freshness: 'current'
              };
            } catch {
              collected[current] = { order, timeline, accountingRead: 'failed', freshness: 'current' };
            }
            publishCompletedRows();
          } else {
            collected[current] = { order, timeline, accountingRead: 'not_requested', freshness: 'current' };
            publishCompletedRows();
          }
          completed += 1;
          if (completed >= nextPublication) {
            nextPublication *= 2;
            publishCompletedRows();
          }
        }
      }));
      await reminderCompletion;
      if (!controller.signal.aborted) setRows(collected.filter((row): row is Row => row !== undefined));
    }).catch(() => {
      if (!controller.signal.aborted) setError('暫時無法讀取案件帳務或案件進度。請按「查詢案件」重試。');
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [query, revision, request]);

  const unresolvedAccounting = rows.filter(row => row.accountingRead === 'failed').length;
  const unresolvedEligibility = unknownScope > 0 && (subTab === 'ongoing' || stage !== 'all' || timing !== 'all');
  const incompleteResults = unresolvedAccounting > 0 || unresolvedEligibility;
  const matched = useMemo(() => rows.filter(row => {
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
  }).sort((left, right) => compareCaseNos(left.order.case_no, right.order.case_no)), [rows, subTab, stage, timing, today]);
  const cursor = cursorHistory[cursorHistory.length - 1] ?? null;
  const remaining = cursor === null ? matched : matched.filter(row => compareCaseNos(row.order.case_no, cursor) > 0);
  const shown = remaining.slice(0, casePageSize);
  const hasNextPage = remaining.length > casePageSize;

  useEffect(() => {
    if (loading || error || incompleteResults) return;
    setCursorHistory(previous => {
      let length = previous.length;
      while (length > 1) {
        const previousCursor = previous[length - 1];
        if (previousCursor == null || matched.some(row => compareCaseNos(row.order.case_no, previousCursor) > 0)) break;
        length -= 1;
      }
      return length === previous.length ? previous : previous.slice(0, length);
    });
  }, [matched, loading, error, incompleteResults]);

  return (
    <section className="case-accounting finance-ongoing-list" aria-label={subTab === 'ongoing' ? '進行中案件清單' : '所有案件清單'}>
      <div className="finance-case-subtabs" role="tablist" aria-label="案件帳務分類">
        <button
          type="button"
          role="tab"
          id="tab-ongoing-cases"
          aria-selected={subTab === 'ongoing'}
          className={`finance-case-subtab ${subTab === 'ongoing' ? 'active' : ''}`}
          onClick={() => { setSubTab('ongoing'); setCursorHistory([null]); }}
        >
          進行中案件
        </button>
        <button
          type="button"
          role="tab"
          id="tab-all-cases"
          aria-selected={subTab === 'all'}
          className={`finance-case-subtab ${subTab === 'all' ? 'active' : ''}`}
          onClick={() => { setSubTab('all'); setCursorHistory([null]); }}
        >
          所有案件
        </button>
      </div>

      <form
        className="case-accounting-card case-accounting-search finance-ongoing-toolbar"
        onSubmit={event => {
          event.preventDefault();
          if (input.trim() !== query) setCursorHistory([null]);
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
          <select aria-label="目前階段" value={stage} onChange={event => { setStage(event.target.value); setCursorHistory([null]); }}>
            <option value="all">全部階段</option>
            {Object.entries(stageLabels).map(([key, label], index) => (
              <option key={key} value={key}>{index + 1}. {label}</option>
            ))}
          </select>
        </label>
        <label>
          時效篩選
          <select aria-label="時效篩選" value={timing} onChange={event => { setTiming(event.target.value); setCursorHistory([null]); }}>
            <option value="all">全部狀態</option>
            <option value="action">目前待處理／待確認</option>
            <option value="future">款項未到期</option>
          </select>
        </label>
        <button className="finance-btn-primary" disabled={loading}>查詢案件</button>
        <div className="finance-ongoing-count" aria-busy={loading}>
          <strong>{loading || error || incompleteResults ? '—' : matched.length}</strong> 案
          <small>查核日 {today}（台灣時間）</small>
        </div>
      </form>

      {loading && <p role="status">正在讀取{subTab === 'ongoing' ? '進行中案件' : '所有案件'}與正式帳務…</p>}
      {error && <p role="alert">{error}</p>}
      {!loading && !error && unresolvedAccounting > 0 && (
        <p role="status">有 {unresolvedAccounting} 案期別待確認，搜尋結果尚未完整。請按「查詢案件」重試。</p>
      )}
      {!loading && !error && unknownScope > 0 && (
        <p role="status">有 {unknownScope} 案暫時無法確認進度，{subTab === 'ongoing' ? '未列入此清單。請到「待辦看板」核對案件進度。' : '可在全部階段與全部狀態中查看。請到「待辦看板」核對案件進度。'}</p>
      )}

      {!error && (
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
                const caseTotal = order.order_status === '成立後未服務' && a
                  ? a.staff_items.filter(item => item.direction === 'payable').reduce((sum, item) => sum + item.expected_ntd, 0)
                  : a?.case_total_ntd;
                const isCompleted = Boolean(a?.ongoing_completed);
                const progress = a?.collection_progress;
                const current = progress?.stage;
                const state = dateStatus(row, today);
                const notice = row.notices?.find(item => item.payment_stage === current);
                const last = lastNotification(notice);
                const staleId = row.freshness === 'stale' ? `${staleDescriptionId}-${order.case_no}` : undefined;
                return (
                  <tr key={order.case_no} data-accounting-case={order.case_no} aria-describedby={staleId}>
                    <td>
                      <button className="finance-btn-link" aria-describedby={staleId} onClick={() => onCase(order.case_no)}>
                        {order.case_no}
                      </button>
                      <small>{order.client_name}</small>
                      {staleId && <small id={staleId}>更新中，顯示上次資料</small>}
                    </td>
                    <td>
                      <span>實際開始 {order.actual_start_date ?? '待確認'}</span>
                      <small>實際結束 {order.actual_end_date ?? '待確認'}</small>
                    </td>
                    <td>{order.staff_display_label ?? order.staff_name ?? '待確認'}</td>
                    <td className="finance-num">{money(caseTotal)}</td>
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
          {!loading && !incompleteResults && !shown.length && (
            <p className="finance-state">
              {subTab === 'ongoing' ? '目前沒有符合條件的進行中案件。' : '目前沒有符合條件的案件。'}
            </p>
          )}
        </div>
      )}

      {!error && (
        <div className="finance-row-actions">
          <span>{loading ? '正在讀取完整搜尋結果…' : incompleteResults
            ? <>搜尋結果尚未完整；本頁顯示 {shown.length} 案</>
            : matched.length <= casePageSize && cursor === null
            ? <>搜尋範圍共 {matched.length} 案；已顯示全部{subTab === 'ongoing' ? '進行中案件' : '案件'}</>
            : <>搜尋範圍共 {matched.length} 案；本頁顯示 {shown.length} 案</>}</span>
          {(matched.length > casePageSize || cursor !== null) && (
            <>
              <button type="button" className="finance-btn-secondary" disabled={loading || cursorHistory.length <= 1} onClick={() => setCursorHistory(previous => previous.slice(0, -1))}>上一頁</button>
              <button type="button" className="finance-btn-secondary" disabled={loading || !hasNextPage} onClick={() => {
                const lastRow = shown[shown.length - 1];
                if (lastRow) setCursorHistory(previous => [...previous, lastRow.order.case_no]);
              }}>下一頁</button>
            </>
          )}
        </div>
      )}
    </section>
  );
}
