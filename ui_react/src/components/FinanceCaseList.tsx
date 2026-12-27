/** Ongoing and all cases list; owner queries supply stages and accounting amounts. */
import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { useAdminOperationsViews, useOperationsQuery } from '../pages/admin_operations_view_cache';
import './FinanceCaseAccounting.css';
import { financeAccountingClient, type FinanceCaseListOrderStatus, type FinanceCaseListPage, type FinanceCaseListStage } from '../api/finance_import/finance_accounting_client';
import { caseListAccountingReview, formatAccountingReasonForUser, noSubsidyRequired } from './case_accounting_presentation';
import { collectionStageLabels, financeMoney as money } from '../shared/finance_presentation';

type Row = FinanceCaseListPage['items'][number] & {
  freshness: 'current' | 'stale';
};
const casePageSize = 20;
const stageLabels = { ...collectionStageLabels, scheme: '設定補助退款方案' } as const;
type StatusFilter = FinanceCaseListOrderStatus | 'all';
const quickStatuses = [
  ['all', '全部狀態'],
  ['in_service', '服務中'],
  ['not_started', '未服務'],
  ['completed', '服務完成'],
  ['terminated_without_service', '成立後未服務'],
] as const satisfies readonly (readonly [StatusFilter, string])[];

function orderStatusTone(status: string) {
  if (['服務中', '歷史訂單－服務中'].includes(status)) return 'in-service';
  if (['訂單成立', '待補件', '洽談中'].includes(status)) return 'not-started';
  if (['訂單完成', '歷史訂單－服務完成', '歷史訂單－帳務完成'].includes(status)) return 'completed';
  return 'neutral';
}

function ServiceDate({ actual, planned, edge }: { actual: string | null; planned: string | null; edge: '開始' | '結束' }) {
  const date = actual ?? planned;
  return (
    <span className="finance-ongoing-date">
      <span className={`finance-date-tag ${actual ? 'actual' : 'planned'}`}>{actual ? '實際' : '預計'}{edge}</span>{' '}
      {date ? <time dateTime={date}>{date}</time> : <span>待確認</span>}
    </span>
  );
}

function taipeiDate() {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
}
function dateStatus(row: Row, today: string) {
  if (row.accounting?.ongoing_completed) return '已結清';
  const progress = row.accounting?.collection_progress;
  if (!progress || !progress.sources_complete) return '來源待確認';
  if (progress.stage === 'settled') return '待完成帳務';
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
  const [orderStatus, setOrderStatus] = useState<StatusFilter>(() => savedSelection.orderStatus);
  const [timing, setTiming] = useState<'all' | 'action' | 'future'>(() => savedSelection.timing);
  const [request, setRequest] = useState(0);
  const prevRevisionRef = useRef(revision);
  const staleDescriptionId = useId();
  const today = taipeiDate();

  useEffect(() => {
    views.finance.selection.subTab = subTab;
    views.finance.selection.query = query;
    views.finance.selection.stage = stage;
    views.finance.selection.orderStatus = orderStatus;
    views.finance.selection.timing = timing;
    views.finance.selection.cursorHistory = [null];
  }, [views, subTab, query, stage, orderStatus, timing]);

  if (prevRevisionRef.current !== revision) {
    prevRevisionRef.current = revision;
    views.finance.caseList.invalidate();
  }

  const queryKey = JSON.stringify([query, subTab, stage, orderStatus, timing, null]);
  const read = useCallback(async (signal: AbortSignal, publish: (page: FinanceCaseListPage) => void) => {
    let cursor: string | null = null;
    let aggregate: FinanceCaseListPage | undefined;
    const identities = new Set<string>();
    const visitedCursors = new Set<string>();
    do {
      signal.throwIfAborted();
      const page: FinanceCaseListPage = await financeAccountingClient.queryCaseList({
        sub_tab: subTab,
        ...(stage === 'all' ? {} : { stage }),
        ...(orderStatus === 'all' ? {} : { order_status: orderStatus }),
        timing,
        page_size: casePageSize,
        ...(query ? { query_text: query } : {}),
        ...(cursor ? { after_case_no: cursor } : {}),
      }, signal);
      signal.throwIfAborted();
      if (page.next_cursor !== null) {
        if (visitedCursors.has(page.next_cursor)) throw new Error('案件查詢游標未前進。');
        visitedCursors.add(page.next_cursor);
      }
      for (const item of page.items) {
        if (identities.has(item.order.case_no)) throw new Error('案件查詢結果重複。');
        identities.add(item.order.case_no);
      }
      aggregate = {
        ...page,
        items: [...(aggregate?.items ?? []), ...page.items],
      };
      cursor = page.next_cursor;
      if (cursor !== null) publish(aggregate);
    } while (cursor !== null);
    return aggregate!;
  }, [query, subTab, stage, orderStatus, timing]);
  const { snapshot, status } = useOperationsQuery({
    cache: views.finance.caseList,
    queryKey,
    read,
    refreshKey: revision + request,
  });

  const loading = status.kind === 'loading' && !snapshot;
  const backgroundLoading = status.kind === 'loading' && !!snapshot;
  const error = status.kind === 'failed' ? '暫時無法讀取案件帳務或案件進度。請按「查詢案件」重試。' : '';
  const pageData = snapshot?.data;
  const rows: Row[] = (pageData?.items ?? []).map(row => ({
    ...row,
    freshness: snapshot?.invalidated || (backgroundLoading && !snapshot?.partial) ? 'stale' : 'current',
  }));
  const totalCount = pageData?.total_count ?? 0;
  const unknownScope = pageData?.unknown_timeline_count ?? 0;
  const unresolvedAccounting = pageData?.unresolved_accounting_count ?? 0;
  const unresolvedCases = pageData?.unresolved_accounting_case_nos ?? [];
  const shown = rows;
  const membershipNeedsAccounting = subTab === 'ongoing' || stage !== 'all' || timing !== 'all';
  const incompleteResults = (membershipNeedsAccounting && unknownScope > 0)
    || (status.kind === 'ready' && shown.length !== totalCount);

  function selectOrderStatus(value: StatusFilter) {
    setOrderStatus(value);
  }

  return (
    <section className="case-accounting finance-ongoing-list" aria-label={subTab === 'ongoing' ? '進行中案件清單' : '所有案件清單'}>
      <div className="finance-case-navigation">
        <div className="finance-case-subtabs" role="tablist" aria-label="案件帳務分類">
          <button
            type="button"
            role="tab"
            id="tab-ongoing-cases"
            aria-selected={subTab === 'ongoing'}
            className={`finance-case-subtab ${subTab === 'ongoing' ? 'active' : ''}`}
            onClick={() => { setSubTab('ongoing'); }}
          >
            進行中案件
          </button>
          <button
            type="button"
            role="tab"
            id="tab-all-cases"
            aria-selected={subTab === 'all'}
            className={`finance-case-subtab ${subTab === 'all' ? 'active' : ''}`}
            onClick={() => { setSubTab('all'); }}
          >
            所有案件
          </button>
        </div>
        <div className="finance-case-status-filters" role="group" aria-label="案件狀態快速篩選">
          {quickStatuses.map(([value, label]) => (
            <button key={value} type="button" aria-pressed={orderStatus === value} onClick={() => selectOrderStatus(value)}>
              {label}
            </button>
          ))}
        </div>
      </div>

      <form
        className="case-accounting-card case-accounting-search finance-ongoing-toolbar"
        onSubmit={event => {
          event.preventDefault();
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
            placeholder="案件編號、客戶、月嫂姓名或工會編號"
            maxLength={50}
          />
        </label>
        <label>
          案件狀態
          <select value={orderStatus} onChange={event => selectOrderStatus(event.target.value as StatusFilter)}>
            {quickStatuses.map(([value, label]) => (
              <option key={value} value={value}>{value === 'all' ? '全部案件狀態' : label}</option>
            ))}
            <option value="cancelled">訂單取消</option>
          </select>
        </label>
        <label>
          目前階段
          <select aria-label="目前階段" value={stage} onChange={event => { setStage(event.target.value as FinanceCaseListStage | 'all'); }}>
            <option value="all">全部階段</option>
            {Object.entries(stageLabels).map(([key, label], index) => (
              <option key={key} value={key}>{index + 1}. {label}</option>
            ))}
          </select>
        </label>
        <label>
          時效篩選
          <select aria-label="時效篩選" value={timing} onChange={event => { setTiming(event.target.value as 'all' | 'action' | 'future'); }}>
            <option value="all">全部狀態</option>
            <option value="action">目前待處理／待確認</option>
            <option value="future">款項未到期</option>
          </select>
        </label>
        <button className="finance-btn-primary" disabled={loading}>查詢案件</button>
        <div className="finance-ongoing-count" aria-busy={loading}>
          <strong>{loading || (error && !snapshot) || incompleteResults ? '—' : totalCount}</strong> 案
          <small>查核日 {today}（台灣時間）</small>
          {!loading && !backgroundLoading && !error && !incompleteResults && <small>搜尋範圍共 {totalCount} 案；已顯示全部{subTab === 'ongoing' ? '進行中案件' : '案件'}</small>}
        </div>
      </form>

      {loading && <p role="status">正在讀取{subTab === 'ongoing' ? '進行中案件' : '所有案件'}與正式帳務…</p>}
      {error && <p role="alert">{error}</p>}
      {snapshot && unresolvedAccounting > 0 && (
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
      {snapshot && unknownScope > 0 && (
        <p role="status">有 {unknownScope} 案暫時無法確認進度，{subTab === 'ongoing' ? '未列入此清單。請到「待辦看板」核對案件進度。' : '可在全部階段與全部狀態中查看。請到「待辦看板」核對案件進度。'}</p>
      )}

      {(!error || snapshot) && (
        <div
          className="finance-table-container"
          aria-busy={loading}
          tabIndex={0}
          role="region"
          aria-label={subTab === 'ongoing' ? '進行中案件七欄，可左右捲動' : '所有案件七欄，可左右捲動'}
        >
          <table className="finance-table finance-ongoing-table">
            <thead>
              <tr>
                <th>案件／客戶</th>
                <th>案件狀態</th>
                <th>服務開始／結束日</th>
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
                const progress = a?.collection_progress;
                const current = progress?.stage;
                const isCompleted = a?.ongoing_completed === true;
                const collectionAndPlanComplete = a?.customer_collection_and_plan_complete === true;
                const noSubsidy = noSubsidyRequired(progress);
                const customerNetCleared = progress?.customer_subsidy_cleared === true;
                const state = dateStatus(row, today);
                const needsReview = row.accounting_read_failed;
                const canWriteOff = !needsReview && !isCompleted && progress?.sources_complete === true
                  && current !== undefined && current !== 'scheme' && current !== 'settled' && (progress.remaining_ntd ?? 0) > 0;
                const pendingReasons = a?.accounting_pending_reasons ?? [];
                const ongoingReasons = a?.ongoing_blocking_reasons ?? [];
                const schemeReason = a?.scheme_pending_reason ?? null;
                const subsidyRecordsNeedReview = schemeReason === 'zero_subsidy_funding_conflict';
                const estimateLabel = a?.estimate_stage === 'rough' ? '粗估階段'
                  : a?.estimate_stage === 'detailed' ? '細估階段' : null;
                const mainStatusLabel = a?.historical_marked ? '歷史人工核銷（無佐證結案）'
                  : subsidyRecordsNeedReview ? '補助紀錄待核對'
                  : isCompleted ? '已結清'
                  : collectionAndPlanComplete || current === 'settled' ? '待完成帳務'
                  : current === 'scheme' ? (customerNetCleared ? '客戶自備款已結清' : '待設定補助方案')
                  : pendingReasons.length > 0 ? '資料待核對'
                  : estimateLabel ?? '資料待核對';
                const badgeLabel = canWriteOff ? `${stageLabels[current]} · ${state}`
                  : isCompleted || subsidyRecordsNeedReview || collectionAndPlanComplete || current === 'settled' ? null
                  : current === 'scheme' ? (customerNetCleared ? '待補助款核銷' : a?.full_subsidy ? '僅限方案 1／3' : '待設定方案')
                  : current ? stageLabels[current] : null;
                const badgeTone = canWriteOff ? (state === '逾期' ? 'overdue' : state === '今日到期' ? 'today' : 'future') : 'completed';
                const reasonTexts = [...new Set([...pendingReasons, ...ongoingReasons])].map(reason => formatAccountingReasonForUser(reason));
                const schemeReasonText = schemeReason ? formatAccountingReasonForUser(schemeReason) : null;
                const review = needsReview ? caseListAccountingReview(pendingReasons) : null;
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
                      <button type="button" className="finance-btn-link finance-ongoing-case-no" aria-describedby={staleId} onClick={() => onCase(order.case_no)}>
                        {order.case_no}
                      </button>
                      <span className="finance-ongoing-customer">{order.client_name}</span>
                      {staleId && <small id={staleId}>更新中，顯示上次資料</small>}
                    </td>
                    <td>
                      <span className={`finance-order-status ${orderStatusTone(order.order_status)}`}>
                        {order.order_status === '訂單成立' ? '訂單成立（未服務）' : order.order_status}
                      </span>
                    </td>
                    <td>
                      <div className="finance-ongoing-dates">
                        <ServiceDate edge="開始" actual={order.actual_start_date} planned={order.start_date ?? order.historical_source_start_date ?? null} />
                        <ServiceDate edge="結束" actual={order.actual_end_date} planned={order.end_date ?? order.historical_source_end_date ?? null} />
                      </div>
                    </td>
                    <td>{order.staff_display_label ?? order.staff_name ?? order.scheduled_staff_display_label ?? order.recommended_staff_display_label ?? '待確認'}</td>
                    <td className="finance-num">{caseTotal == null ? '—' : money(caseTotal)}</td>
                    <td>
                      <div className="finance-ongoing-item">
                        {needsReview ? (
                          <button type="button" className="finance-btn-link" onClick={() => onCase(order.case_no)}>
                            <strong>帳務待查核（點擊開啟）</strong>
                          </button>
                        ) : !canWriteOff && <strong>{mainStatusLabel}</strong>}
                        {!needsReview && badgeLabel && <span className={`finance-ongoing-status ${badgeTone}`}>
                          {badgeLabel}
                        </span>}
                        {review ? (
                          <div className="finance-ongoing-review">
                            <strong>錯誤來源：{review.source}</strong>
                            {review.details.map(detail => <span key={detail}>{detail}</span>)}
                          </div>
                        ) : isCompleted ? (
                          <small>{subsidyRecordsNeedReview ? schemeReasonText
                            : noSubsidy ? '客戶自備款已結清 · 無補助' : '客戶款已齊 · 方案已設定'}</small>
                        ) : (collectionAndPlanComplete || current === 'settled') && ongoingReasons.length > 0 ? (
                          <small>{[...new Set(ongoingReasons)].map(reason => formatAccountingReasonForUser(reason)).join(' ')}</small>
                        ) : current === 'scheme' ? (
                          (schemeReasonText || reasonTexts[0]) && <small>{schemeReasonText || reasonTexts[0]}</small>
                        ) : canWriteOff ? (
                          <>
                            <span>待收 {money(progress.remaining_ntd)}</span>
                            <small>{progress.due_date ? '原到期日 ' + progress.due_date : '到期日待確認'}</small>
                            {(progress.received_ntd ?? 0) > 0 && (
                              <small>部分已收 {money(progress.received_ntd)}</small>
                            )}
                            {subsidyRecordsNeedReview && <small>{schemeReasonText}</small>}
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
          {!loading && !backgroundLoading && !error && !incompleteResults && !shown.length && (
            <p className="finance-state">
              {subTab === 'ongoing' ? '目前沒有符合條件的進行中案件。' : '目前沒有符合條件的案件。'}
            </p>
          )}
        </div>
      )}

      {snapshot && (backgroundLoading || error || incompleteResults) && (
        <div className="finance-row-actions" role="status">
          <span>{incompleteResults ? '搜尋結果尚未完整；' : ''}已載入 {shown.length} / {totalCount} 案
            {backgroundLoading ? '（更新中）' : error ? '（讀取中斷，已保留資料）' : ''}</span>
          {error && <button type="button" className="finance-btn-secondary" onClick={() => {
            views.finance.caseList.invalidate();
            setRequest(value => value + 1);
          }}>重試載入其餘資料</button>}
        </div>
      )}
    </section>
  );
}
