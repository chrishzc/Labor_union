/** Ongoing and all cases list; owner queries supply stages and accounting amounts. */
import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { useAdminOperationsViews } from '../pages/admin_operations_view_cache';
import { useOperationsQuery } from '../pages/admin_operations_view_cache';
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
  initialSubTab,
}: {
  onCase: (caseNo: string, noticeStage?: 'deposit' | 'first' | 'second') => void;
  revision?: number;
  initialSubTab?: 'ongoing' | 'all';
}) {
  const views = useAdminOperationsViews();
  const savedSelection = views.finance.selection;
  const [subTab, setSubTab] = useState<'ongoing' | 'all'>(() => initialSubTab ?? savedSelection.subTab);
  const [input, setInput] = useState(() => savedSelection.query);
  const [query, setQuery] = useState(() => savedSelection.query);
  const [stage, setStage] = useState<FinanceCaseListStage | 'all'>(() => savedSelection.stage as FinanceCaseListStage | 'all');
  const [timing, setTiming] = useState<'all' | 'action' | 'future'>(() => savedSelection.timing);
  const [request, setRequest] = useState(0);
  const [cursorHistory, setCursorHistory] = useState<Array<string | null>>(() => (
    initialSubTab && initialSubTab !== savedSelection.subTab ? [null] : [...savedSelection.cursorHistory]
  ));
  const prevRevisionRef = useRef(revision);
  const staleDescriptionId = useId();
  const today = taipeiDate();

  useEffect(() => {
    views.finance.selection.subTab = subTab;
    views.finance.selection.query = query;
    views.finance.selection.stage = stage;
    views.finance.selection.timing = timing;
    views.finance.selection.cursorHistory = [...cursorHistory];
  }, [views, subTab, query, stage, timing, cursorHistory]);

  if (prevRevisionRef.current !== revision) {
    prevRevisionRef.current = revision;
    views.finance.caseList.invalidate();
  }

  const cursor = cursorHistory.at(-1) ?? null;
  const queryKey = JSON.stringify([query, subTab, stage, timing, cursor]);
  const read = useCallback((signal: AbortSignal) => financeAccountingClient.queryCaseList({
    sub_tab: subTab,
    ...(stage === 'all' ? {} : { stage }),
    timing,
    page_size: casePageSize,
    ...(query ? { query_text: query } : {}),
    ...(cursor ? { after_case_no: cursor } : {}),
  }, signal), [query, subTab, stage, timing, cursor]);
  const { snapshot, status } = useOperationsQuery({
    cache: views.finance.caseList,
    queryKey,
    read,
    refreshKey: revision + request,
  });

  useEffect(() => {
    if (
      status.kind === 'ready'
      && snapshot
      && !snapshot.data.items.length
      && cursor !== null
      && !snapshot.data.unknown_timeline_count
    ) {
      setCursorHistory(previous => previous.slice(0, -1));
    }
  }, [status.kind, snapshot, cursor]);

  const loading = status.kind === 'loading';
  const error = status.kind === 'failed' ? '暫時無法讀取案件帳務或案件進度。請按「查詢案件」重試。' : '';
  const pageData = snapshot?.data;
  const rows: Row[] = (pageData?.items ?? []).map(row => ({
    ...row,
    freshness: loading || snapshot?.invalidated ? 'stale' : 'current',
  }));
  const totalCount = pageData?.total_count ?? 0;
  const unknownScope = pageData?.unknown_timeline_count ?? 0;
  const unresolvedAccounting = pageData?.unresolved_accounting_count ?? 0;
  const unresolvedCases = pageData?.unresolved_accounting_case_nos ?? [];
  const nextCursor = pageData?.next_cursor ?? null;
  const hasNextPage = nextCursor !== null;
  const shown = rows;
  const membershipNeedsAccounting = subTab === 'ongoing' || stage !== 'all' || timing !== 'all';
  const incompleteResults = membershipNeedsAccounting && unknownScope > 0;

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
          views.finance.caseList.invalidate();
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
        <div>
          <p role="status">有 {unresolvedAccounting} 案帳務異常待查核，已保留於清單中，請點擊該案查看</p>
          {unresolvedCases.length > 0 && <div role="group" aria-label="帳務異常案號">
            {unresolvedCases.map(caseNo => (
              <button key={caseNo} type="button" className="finance-btn-link" onClick={() => onCase(caseNo)}>
                {caseNo}
              </button>
            ))}
            {unresolvedAccounting > unresolvedCases.length && <span>…等共 {unresolvedAccounting} 案</span>}
          </div>}
        </div>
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
                <th className="finance-num">案件總額</th>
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
                const customerNetCleared = progress?.customer_subsidy_cleared === true;
                const state = dateStatus(row, today);
                const needsReview = row.accounting_read_failed;
                const canWriteOff = !needsReview && !isCompleted && progress?.sources_complete === true
                  && progress.stage !== 'scheme' && (progress.remaining_ntd ?? 0) > 0;
                const pendingReasons = a?.accounting_pending_reasons ?? [];
                const schemeReason = a?.scheme_pending_reason ?? null;
                const estimateLabel = a?.estimate_stage === 'rough' ? '粗估階段'
                  : a?.estimate_stage === 'detailed' ? '細估階段' : null;
                const mainStatusLabel = a?.historical_marked ? '歷史人工核銷（無佐證結案）'
                  : isCompleted ? '已結清'
                  : canWriteOff ? '可以銷帳'
                  : current === 'scheme' ? (customerNetCleared ? '客戶自備款已結清' : '待設定補助方案')
                  : pendingReasons.length > 0 ? '資料待核對'
                  : estimateLabel ?? '資料待核對';
                const badgeLabel = canWriteOff ? `${stageLabels[progress.stage]} · ${state}`
                  : isCompleted ? null
                  : current === 'scheme' ? (customerNetCleared ? '待補助款核銷' : a?.full_subsidy ? '僅限方案 1／3' : '待設定方案')
                  : current ? stageLabels[current] : null;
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
                  <tr
                    key={order.case_no}
                    data-accounting-case={order.case_no}
                    aria-describedby={staleId}
                    onClick={needsReview ? event => {
                      if (event.target instanceof Element && !event.target.closest('button')) onCase(order.case_no);
                    } : undefined}
                  >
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
                    <td>{order.staff_display_label ?? order.staff_name ?? order.scheduled_staff_display_label ?? order.recommended_staff_display_label ?? '待確認'}</td>
                    <td className="finance-num">{caseTotal == null ? '—' : money(caseTotal)}</td>
                    <td>
                      <div className="finance-ongoing-item">
                        {needsReview ? (
                          <button type="button" className="finance-btn-link" onClick={() => onCase(order.case_no)}>
                            <strong>帳務待查核（點擊開啟）</strong>
                          </button>
                        ) : <strong>{mainStatusLabel}</strong>}
                        {!needsReview && badgeLabel && <span className={`finance-ongoing-status ${badgeTone}`}>
                          {badgeLabel}
                        </span>}
                        {needsReview ? null : isCompleted ? (
                          <small>客戶款已齊 · 方案已設定</small>
                        ) : current === 'scheme' ? (
                          (schemeReasonText || reasonTexts[0]) && <small>{schemeReasonText || reasonTexts[0]}</small>
                        ) : canWriteOff ? (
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
                        ) : estimateLabel ? (
                          <small>尚未進入正式三期收款。</small>
                        ) : (
                          <small>期款來源待確認。</small>
                        )}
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
