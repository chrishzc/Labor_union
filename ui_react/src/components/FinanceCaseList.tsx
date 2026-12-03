/** Ongoing and all cases list; owner queries supply stages and accounting amounts. */
import { useEffect, useId, useRef, useState } from 'react';
import './FinanceCaseAccounting.css';
import { financeAccountingClient, type FinanceCaseListPage, type FinanceCaseListStage } from '../api/finance_import/finance_accounting_client';
import { accountingReason } from './case_accounting_presentation';
import { financeMoney } from './FinanceReceiptsWorkspace';

type Row = FinanceCaseListPage['items'][number] & {
  freshness: 'current' | 'stale';
};
const casePageSize = 20;
const stageLabels = { deposit: '訂金', first: '第一期', second: '第二期', scheme: '設定補助退款方案' };
const money = (value: number | bigint | null | undefined) => financeMoney(value ?? 0);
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
    }, signal).then(page => {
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
                const canWriteOff = !isCompleted && Boolean(progress?.sources_complete && current && current !== 'scheme' && (progress.remaining_ntd ?? 0) > 0);
                const pendingReasons = a?.accounting_pending_reasons ?? [];
                const schemeReason = a?.scheme_pending_reason ?? null;
                const hasFormal = Boolean(a?.has_formal_obligations);
                const hasEstimate = caseTotal !== null && caseTotal !== undefined;
                const needsDataReview = !isCompleted && !canWriteOff && current !== 'scheme' && (
                  pendingReasons.length > 0 || (!progress?.sources_complete && hasFormal)
                );
                const inEstimateStage = !isCompleted && !canWriteOff && current !== 'scheme' && !needsDataReview && !hasFormal && hasEstimate;
                const mainStatusLabel = isCompleted
                  ? '已結清'
                  : canWriteOff
                  ? '可以銷帳'
                  : current === 'scheme'
                  ? '待設定補助方案'
                  : needsDataReview
                  ? '尚無法銷帳（資料待核對）'
                  : inEstimateStage
                  ? '粗估／細估階段'
                  : row.accounting_read_failed
                  ? '帳務讀取失敗'
                  : '尚未建帳';
                const badgeLabel = canWriteOff
                  ? `${stageLabels[current as FinanceCaseListStage]} · ${state}`
                  : isCompleted
                  ? '已結清'
                  : current === 'scheme'
                  ? '待設定方案'
                  : needsDataReview
                  ? '資料待核對'
                  : inEstimateStage
                  ? '粗估／細估中'
                  : row.accounting_read_failed
                  ? '讀取失敗'
                  : '未建帳';
                const badgeTone = canWriteOff ? (state === '未到期' ? 'future' : 'overdue') : 'completed';
                const reasonTexts = pendingReasons.map(accountingReason);
                const schemeReasonText = schemeReason ? accountingReason(schemeReason) : null;
                const clientLineLabel = row.client_line_name
                  ? `LINE：${row.client_line_name}`
                  : row.client_line_bound
                  ? 'LINE：已綁定（名稱未取得）'
                  : 'LINE：未綁定';
                const staleId = row.freshness === 'stale' ? `${staleDescriptionId}-${order.case_no}` : undefined;
                return (
                  <tr key={order.case_no} data-accounting-case={order.case_no} aria-describedby={staleId}>
                    <td>
                      <button className="finance-btn-link" aria-describedby={staleId} onClick={() => onCase(order.case_no)}>
                        {order.case_no}
                      </button>
                      <small>{order.client_name}</small>
                      <small>{clientLineLabel}</small>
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
                        <strong>{mainStatusLabel}</strong>
                        <span className={`finance-ongoing-status ${badgeTone}`}>
                          {badgeLabel}
                        </span>
                        {isCompleted ? (
                          <small>客戶款已齊 · 方案已設定</small>
                        ) : current === 'scheme' ? (
                          schemeReasonText && <small title={schemeReasonText}>{schemeReasonText}</small>
                        ) : progress?.sources_complete ? (
                          <>
                            <span>待收 {money(progress.remaining_ntd)}</span>
                            <small>{progress.due_date ? '原到期日 ' + progress.due_date : '到期日待確認'}</small>
                            {(progress.received_ntd ?? 0) > 0 && (
                              <small>部分已收 {money(progress.received_ntd)}</small>
                            )}
                          </>
                        ) : reasonTexts.length > 0 ? (
                          <small title={reasonTexts.join('；')}>
                            {reasonTexts[0]}
                            {reasonTexts.length > 1 ? `（另有 ${reasonTexts.length - 1} 項待核對）` : ''}
                          </small>
                        ) : needsDataReview ? (
                          <small>沒有原期款證據，請進案件明細核對。</small>
                        ) : inEstimateStage ? (
                          <small>尚未進入正式三期收款。</small>
                        ) : null}
                      </div>
                    </td>
                    <td>
                      <div className="finance-ongoing-actions">
                        <button className="finance-btn-secondary" onClick={() => onCase(order.case_no)}>
                          查看案件
                        </button>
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
