/** Ongoing and all cases list; owner queries supply stages and accounting amounts. */
import { useEffect, useId, useRef, useState } from 'react';
import './FinanceCaseAccounting.css';
import { financeAccountingClient, type FinanceCaseListPage, type FinanceCaseListStage } from '../api/finance_import/finance_accounting_client';
import { financeMoney } from './FinanceReceiptsWorkspace';
import { paymentOverdueReminderClient, type CasePaymentReminder } from '../api/line_order_groups/payment_overdue_reminder_client';
import { lastNotification, notificationTime, notificationStatus } from './FinanceCaseNotice';

type Row = FinanceCaseListPage['items'][number] & {
  notices?: CasePaymentReminder[];
  freshness: 'current' | 'stale';
};
const casePageSize = 20;
const stageLabels = { deposit: '訂金', first: '第一期', second: '第二期', scheme: '設定補助退款方案' };
const money = (value: number | bigint | null | undefined) => value == null ? '待確認' : financeMoney(value);
function taipeiDate() {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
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
  const [stage, setStage] = useState<FinanceCaseListStage | 'all'>('all');
  const [timing, setTiming] = useState<'all' | 'action' | 'future'>('all');
  const [request, setRequest] = useState(0);
  const [unknownScope, setUnknownScope] = useState(0);
  const [cursorHistory, setCursorHistory] = useState<Array<string | null>>([null]);
  const [unresolvedAccounting, setUnresolvedAccounting] = useState(0);
  const [totalCount, setTotalCount] = useState(0);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const scopeRef = useRef('');
  const staleDescriptionId = useId();
  const today = taipeiDate();

  const cursor = cursorHistory.at(-1) ?? null;
  const hasNextPage = nextCursor !== null;
  const shown = rows;
  const membershipNeedsAccounting = subTab === 'ongoing' || stage !== 'all' || timing !== 'all';
  const incompleteResults = membershipNeedsAccounting && (unresolvedAccounting > 0 || unknownScope > 0);

  useEffect(() => {
    const scope = JSON.stringify([query, subTab, stage, timing, cursor]);
    if (scopeRef.current !== scope) {
      scopeRef.current = scope;
      setRows([]);
    } else {
      setRows(previous => previous.map(row => ({ ...row, freshness: 'stale' })));
    }
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setError('');
    void financeAccountingClient.queryCaseList({
      sub_tab: subTab,
      ...(stage === 'all' ? {} : { stage }),
      timing,
      page_size: casePageSize,
      ...(query ? { query_text: query } : {}),
      ...(cursor ? { after_case_no: cursor } : {}),
    }, signal).then(async page => {
      if (signal.aborted) return;
      if (!page.items.length && cursor !== null && !page.unresolved_accounting_count && !page.unknown_timeline_count) {
        setCursorHistory(previous => previous.slice(0, -1));
        return;
      }
      setRows(page.items.map(row => ({ ...row, freshness: 'current' })));
      setTotalCount(page.total_count);
      setUnknownScope(page.unknown_timeline_count);
      setUnresolvedAccounting(page.unresolved_accounting_count);
      setNextCursor(page.next_cursor);
      const reminderCases = page.items.flatMap(({ order, accounting }) =>
        accounting && !accounting.ongoing_completed
          && accounting.collection_progress?.sources_complete
          && accounting.collection_progress.stage !== 'scheme' ? [order.case_no] : []);
      if (reminderCases.length) {
        await paymentOverdueReminderClient.cases(reminderCases, signal).then(results => {
          if (signal.aborted) return;
          const notices = new Map(results.flatMap(result => result.status === 'success'
            ? [[result.case_no, result.notices] as const] : []));
          setRows(previous => previous.map(row => ({
            ...row, notices: notices.get(row.order.case_no),
          })));
        }).catch(() => {});
      }
    }).catch(() => {
      if (!signal.aborted) setError('暫時無法讀取案件帳務或案件進度。請按「查詢案件」重試。');
    }).finally(() => {
      if (!signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [query, revision, request, subTab, stage, timing, cursor]);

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
          <select aria-label="目前階段" value={stage} onChange={event => { setStage(event.target.value as FinanceCaseListStage | 'all'); setCursorHistory([null]); }}>
            <option value="all">全部階段</option>
            {Object.entries(stageLabels).map(([key, label], index) => (
              <option key={key} value={key}>{index + 1}. {label}</option>
            ))}
          </select>
        </label>
        <label>
          時效篩選
          <select aria-label="時效篩選" value={timing} onChange={event => { setTiming(event.target.value as 'all' | 'action' | 'future'); setCursorHistory([null]); }}>
            <option value="all">全部狀態</option>
            <option value="action">目前待處理／待確認</option>
            <option value="future">款項未到期</option>
          </select>
        </label>
        <button className="finance-btn-primary" disabled={loading}>查詢案件</button>
        <div className="finance-ongoing-count" aria-busy={loading}>
          <strong>{loading || error || incompleteResults ? '—' : totalCount}</strong> 案
          <small>查核日 {today}（台灣時間）</small>
        </div>
      </form>

      {loading && <p role="status">正在讀取{subTab === 'ongoing' ? '進行中案件' : '所有案件'}與正式帳務…</p>}
      {error && <p role="alert">{error}</p>}
      {!loading && !error && unresolvedAccounting > 0 && (
        <p role="status">{membershipNeedsAccounting
          ? `有 ${unresolvedAccounting} 案期別待確認，搜尋結果尚未完整。`
          : `本頁有 ${unresolvedAccounting} 案帳務待確認，案件總數不受影響。`}請按「查詢案件」重試。</p>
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
                const caseTotal = a?.case_total_ntd;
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
                            : '待收' + stageLabels[current as FinanceCaseListStage]}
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
                        {row.freshness==='current'&&!isCompleted&&current&&current!=='scheme'&&progress?.sources_complete&&(progress.remaining_ntd??0)>0&&notice?.can_send&&(notice.payment?.remaining_amount_ntd??0)>0&&!notice.history.some(task=>['pending','processing','retryable_failed'].includes(task.status))&&<button className="finance-btn-primary" onClick={()=>onCase(order.case_no,current)}>發出提醒</button>}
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
            : totalCount <= casePageSize && cursor === null
            ? <>搜尋範圍共 {totalCount} 案；已顯示全部{subTab === 'ongoing' ? '進行中案件' : '案件'}</>
            : <>搜尋範圍共 {totalCount} 案；本頁顯示 {shown.length} 案</>}</span>
          {(totalCount > casePageSize || cursor !== null) && (
            <>
              <button type="button" className="finance-btn-secondary" disabled={loading || cursorHistory.length <= 1} onClick={() => setCursorHistory(previous => previous.slice(0, -1))}>上一頁</button>
              <button type="button" className="finance-btn-secondary" disabled={loading || !hasNextPage} onClick={() => {
                if (nextCursor) setCursorHistory(previous => [...previous, nextCursor]);
              }}>下一頁</button>
            </>
          )}
        </div>
      )}
    </section>
  );
}
