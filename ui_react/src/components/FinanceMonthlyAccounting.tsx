import { useCallback, useEffect, useRef, useState } from 'react';
import { taipeiDate } from '../shared/taipeiTime';
import { useAdminOperationsViews, useOperationsQuery } from '../pages/admin_operations_view_cache';
import { monthlyAccountingClient, type AccountingRange, type MonthlyAccountingReport } from '../api/finance_import/monthly_accounting_client';
import { accountsPayableExportClient } from '../api/accounts_payable/accounts_payable_export_client';
import { AccountsPayableExportPreflight } from './AccountsPayableExportPreflight';
import { useStaffIdentityLabels } from './StaffIdentityProvider';
import { financeMoney } from './FinanceReceiptsWorkspace';
import './FinanceMonthlyAccounting.css';

type MonthRow = MonthlyAccountingReport['rows'][number];
type MonthlyItem = MonthRow['items'][number];
type Direction = 'payable' | 'receivable';
type ReceiptFilter = 'all' | 'overdue' | 'not-overdue';
type MonthlyCache = ReturnType<typeof useAdminOperationsViews>['finance']['monthly'];
type MonthlyProps = {
  onCase: (caseNo: string) => void;
  initialRange?: AccountingRange;
  onRangeChange?: (range: AccountingRange) => void;
  revision?: number;
};

const categories = { all: '全部案件', subsidy: '僅市民補助案', non_citizen: '僅非市民自費案' };
const payoutName = { sinopac: '永豐', taishin: '台新' };
const flowTabs = [
  { value: 'payable', label: '應付明細（出）' },
  { value: 'receivable', label: '未核銷收款（進）' },
] as const;

function offsetMonth(month: string, offset: number): string {
  const [year, number] = month.split('-').map(Number);
  return new Date(Date.UTC(year, number - 1 + offset, 1)).toISOString().slice(0, 7);
}

function defaultRange(): AccountingRange {
  const start_month = taipeiDate().slice(0, 7);
  return { start_month, end_month: start_month, category: 'all' };
}

function rangeKey(range: AccountingRange) {
  return `${range.start_month}:${range.end_month}:${range.category}`;
}

function useMonthlyReport(cache: MonthlyCache, range: AccountingRange, refreshKey: number) {
  const read = useCallback((signal: AbortSignal) => monthlyAccountingClient.query(range, signal), [range]);
  const { snapshot, status } = useOperationsQuery({ cache, queryKey: rangeKey(range), read, refreshKey });
  return {
    data: snapshot?.data,
    refreshing: status.kind === 'loading',
    error: status.kind === 'failed'
      ? (status.error instanceof Error ? status.error.message : '月份資料暫時無法取得，請重新查詢。')
      : undefined,
  };
}

function isOverdue(item: MonthlyItem, asOf: string) {
  return item.due_date !== null && item.due_date < asOf;
}

function totalRemaining(items: readonly MonthlyItem[]) {
  return items.reduce((sum, item) => sum + BigInt(item.remaining_ntd), 0n);
}

function totalExpected(items: readonly MonthlyItem[]) {
  return items.reduce((sum, item) => sum + BigInt(item.expected_ntd), 0n);
}

function FlowSummary({ direction, label, expected, remaining, count, overdue, onSelect }: {
  direction: Direction; label: string; expected: bigint; remaining: bigint;
  count: number; overdue: number; onSelect: () => void;
}) {
  const incoming = direction === 'receivable';
  const settled = expected - remaining;
  const progress = expected <= 0n ? 0n : (settled * 100n + expected / 2n) / expected;
  const short = incoming ? '收' : '付';
  return <article className={`monthly-flow-summary monthly-flow-summary-${direction}`}>
    <h3><button type="button" className="finance-btn-link" onClick={onSelect}>
      {incoming ? '進' : '出'}｜{label} {incoming ? '收款總覽（客戶應收）' : '付款總覽（月嫂／退費）'}
    </button></h3>
    <div className="monthly-flow-values">
      <div><span>應{short}總計</span><strong>{financeMoney(expected)}</strong><small>已{short} {financeMoney(settled)}</small></div>
      <div><span>待{short}餘額（未核銷）</span><strong>{financeMoney(remaining)}</strong>
        <small>{incoming ? '未收' : '未核銷待付'} {count} 筆
          {overdue > 0 && <span className="monthly-flow-overdue"> · 逾期 {overdue} 筆</span>}
        </small>
      </div>
    </div>
    <p>已{short} ＋ 待{short} ＝ 應{short} <strong>{incoming ? '收款' : '撥款'}進度 {progress.toString()}%</strong></p>
  </article>;
}

function OpenFlowTable({ items, direction, asOf, onCase, forecast = false }: {
  forecast?: boolean;
  items: readonly MonthlyItem[]; direction: Direction; asOf: string; onCase: MonthlyProps['onCase'];
}) {
  const staffIdentity = useStaffIdentityLabels();
  const outgoing = direction === 'payable';
  if (!items.length) return <p className="finance-state">目前條件下沒有{outgoing ? '應付' : '未核銷收款'}項目。</p>;
  return <div className="finance-table-container"><table className="finance-table" aria-label={forecast ? '月嫂付款預估' : outgoing ? '應付明細' : '未核銷收款明細'}>
    <thead><tr><th>{outgoing ? '案號／對象' : '案號／客戶'}</th>{outgoing && <th>撥款帳戶</th>}
      <th>{outgoing ? '用途' : '應收項目'}</th><th>{outgoing ? '預計撥款日' : '應收到期日'}</th>{!outgoing && <th>逾期狀態</th>}
      <th>應{outgoing ? '付' : '收'}金額</th><th>已{outgoing ? '付' : '收'}金額</th><th>待{outgoing ? '付' : '收'}餘額</th><th>操作</th>
    </tr></thead>
    <tbody>{items.map(item => <tr key={`${item.case_no}:${item.identity}`}>
      <td>{item.case_no}<small className="finance-secondary">{item.staff_id != null || item.staff_union_no
        ? staffIdentity.label(item.staff_id, item.party, item.staff_union_no) : item.party}</small></td>
      {outgoing && <td>{item.payout_account ? payoutName[item.payout_account] : '未分配'}</td>}
      <td>{item.label}</td><td>{item.due_date ?? '尚未排期'}</td>
      {!outgoing && <td className={isOverdue(item, asOf) ? 'monthly-flow-overdue' : undefined}>
        {isOverdue(item, asOf) ? '已逾期' : item.due_date === asOf ? '今日到期' : '未到期'}
      </td>}
      <td className="finance-num">{financeMoney(item.expected_ntd)}</td>
      <td className="finance-num">{financeMoney(BigInt(item.actual_ntd) + BigInt(item.noncash_ntd))}</td>
      <td className="finance-num">{financeMoney(item.remaining_ntd)}</td>
      <td><button type="button" className="finance-btn-secondary" onClick={() => onCase(item.case_no)}>查看案件</button></td>
    </tr>)}</tbody>
  </table></div>;
}

export function FinanceMonthlyAccounting({ onCase, initialRange, onRangeChange, revision = 0 }: MonthlyProps) {
  const views = useAdminOperationsViews();
  const [range, setRange] = useState<AccountingRange>(() => initialRange ?? defaultRange());
  const [draft, setDraft] = useState(range);
  const [selectedMonth, setSelectedMonth] = useState<string>();
  const [tab, setTab] = useState<Direction>('payable');
  const [account, setAccount] = useState<'all' | keyof typeof payoutName | 'unassigned'>('all');
  const [receiptFilter, setReceiptFilter] = useState<ReceiptFilter>('all');
  const [invalid, setInvalid] = useState('');
  const [manualRefresh, setManualRefresh] = useState(0);
  const prevRevision = useRef(revision);
  if (prevRevision.current !== revision) {
    prevRevision.current = revision;
    views.finance.monthly.invalidate();
  }
  const { data, error, refreshing } = useMonthlyReport(views.finance.monthly, range, revision + manualRefresh);
  const singleMonth = range.start_month === range.end_month;
  const rangeLabel = singleMonth ? range.start_month : `${range.start_month} ～ ${range.end_month}`;
  const months = data?.rows.map(row => row.month) ?? [];
  const rows = data?.rows.filter(row => !selectedMonth || row.month === selectedMonth) ?? [];
  const asOf = data?.as_of ?? taipeiDate();
  const allItems = rows.flatMap(row => row.items);
  const incoming = allItems
    .filter(item => item.direction === 'receivable' && BigInt(item.remaining_ntd) > 0n)
    .sort((a, b) => Number(isOverdue(b, asOf)) - Number(isOverdue(a, asOf)) || (a.due_date ?? '').localeCompare(b.due_date ?? ''));
  const outgoing = allItems.filter(item => item.direction === 'payable');
  const overdue = incoming.filter(item => isOverdue(item, asOf)).length;
  const loadedPriorOverdue = selectedMonth
    ? (data?.rows ?? []).filter(row => row.month < selectedMonth).flatMap(row => row.items)
      .filter(item => item.direction === 'receivable' && BigInt(item.remaining_ntd) > 0n && isOverdue(item, asOf))
    : [];
  const priorOverdueCount = (data?.prior_overdue_receivable_count ?? 0) + loadedPriorOverdue.length;
  const priorOverdueAmount = BigInt(data?.prior_overdue_receivable_ntd ?? 0) + totalRemaining(loadedPriorOverdue);
  const undatedItems = data?.undated_items ?? [];
  const total = (key: 'expected_in_ntd' | 'expected_out_ntd' | 'remaining_in_ntd' | 'remaining_out_ntd') =>
    rows.reduce((sum, row) => sum + BigInt(row[key]), 0n);
  const forecasts = rows.flatMap(row => row.forecast_items ?? []);
  const hasUnassigned = outgoing.some(item => item.payout_account == null);
  const accountOptions = hasUnassigned
    ? (['all', 'sinopac', 'taishin', 'unassigned'] as const)
    : (['all', 'sinopac', 'taishin'] as const);
  const effectiveAccount = account === 'unassigned' && !hasUnassigned ? 'all' : account;
  const visibleItems = tab === 'payable'
    ? outgoing.filter(item =>
        effectiveAccount === 'all'
          ? true
          : effectiveAccount === 'unassigned'
            ? item.payout_account == null
            : item.payout_account === effectiveAccount)
    : incoming.filter(item => receiptFilter === 'all' || isOverdue(item, asOf) === (receiptFilter === 'overdue'));
  const month = taipeiDate().slice(0, 7);
  const previousMonth = offsetMonth(month, -1);
  const presets = [
    { label: '本月', start_month: month, end_month: month },
    { label: '上個月', start_month: previousMonth, end_month: previousMonth },
    { label: '近三個月', start_month: offsetMonth(month, -2), end_month: month },
  ];
  const summaryDownload = useRef<AbortController | null>(null);
  const payablesDownloadRequest = useRef<AbortController | null>(null);
  const [summaryDownloading, setSummaryDownloading] = useState(false);
  const [payablesDownloading, setPayablesDownloading] = useState(false);
  const [payablesDownloadNotice, setPayablesDownloadNotice] = useState('');
  const [showPayablesModal, setShowPayablesModal] = useState(false);
  const payablesDialog = useRef<HTMLDialogElement>(null);
  const payablesTrigger = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const dialog = payablesDialog.current;
    if (!showPayablesModal || !dialog) return;
    const trigger = payablesTrigger.current;
    dialog.showModal();
    return () => { dialog.close(); trigger?.focus(); };
  }, [showPayablesModal]);
  const [payablesTargetMonth, setPayablesTargetMonth] = useState(range.start_month);
  useEffect(() => () => {
    summaryDownload.current?.abort();
    payablesDownloadRequest.current?.abort();
  }, []);

  function reload() {
    views.finance.monthly.invalidate();
    setManualRefresh(value => value + 1);
  }

  function query(next: AccountingRange) {
    if (!next.start_month || !next.end_month || next.start_month > next.end_month) {
      setInvalid('起始月份不可晚於結束月份。');
      return;
    }
    setInvalid('');
    setDraft(next);
    setSelectedMonth(undefined);
    if (rangeKey(next) === rangeKey(range)) {
      reload();
      return;
    }
    setRange(next);
    onRangeChange?.(next);
  }

  function includePriorOverdue() {
    const earliest = data?.earliest_prior_overdue_month;
    setTab('receivable');
    setReceiptFilter('overdue');
    if (earliest && earliest < range.start_month) query({ ...range, start_month: earliest });
    else setSelectedMonth(undefined);
  }

  function saveDownload(blob: Blob, filename: string) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    setPayablesDownloadNotice(`已送出下載：${filename}`);
  }

  async function exportSummary() {
    if (summaryDownloading) return;
    const controller = new AbortController();
    summaryDownload.current = controller;
    setSummaryDownloading(true);
    setPayablesDownloadNotice('');
    const exportRange = selectedMonth ? { ...range, start_month: selectedMonth, end_month: selectedMonth } : range;
    try {
      const blob = await monthlyAccountingClient.download(exportRange, 'due', controller.signal);
      if (!controller.signal.aborted) saveDownload(blob, `monthly-accounting-${exportRange.start_month}-${exportRange.end_month}.xlsx`);
    } catch {
      if (!controller.signal.aborted) setPayablesDownloadNotice('下載每月摘要失敗，請重新查詢後再試。');
    } finally {
      if (!controller.signal.aborted) setSummaryDownloading(false);
    }
  }

  async function exportPayablesXlsx(target = payablesTargetMonth) {
    if (payablesDownloading) return;
    const controller = new AbortController();
    payablesDownloadRequest.current = controller;
    setPayablesDownloading(true);
    setPayablesDownloadNotice('');
    try {
      const artifact = await accountsPayableExportClient.download(target, controller.signal);
      if (!controller.signal.aborted) {
        saveDownload(artifact.blob, artifact.filename);
        setShowPayablesModal(false);
      }
    } catch {
      if (!controller.signal.aborted) setPayablesDownloadNotice('下載應付帳款 Excel 失敗，請確認登入與付款資料後重試。');
    } finally {
      if (!controller.signal.aborted) setPayablesDownloading(false);
    }
  }

  return <section className="finance-monthly" aria-label="每月帳務">
    <div className="finance-section-heading"><h2>每月帳務</h2>
      <div className="finance-heading-actions">
        <button type="button" className="finance-btn-secondary" disabled={summaryDownloading || !rows.some(row => row.items.length > 0)} onClick={() => void exportSummary()}>下載每月摘要 Excel</button>
        <button type="button" className="finance-btn-secondary" data-control-id="finance.accounts-payable.export-xlsx" ref={payablesTrigger}
          disabled={payablesDownloading} onClick={() => { setPayablesTargetMonth(selectedMonth ?? range.start_month); setShowPayablesModal(true); }}>匯出應付帳款 Excel（會計十欄版）</button>
      </div>
    </div>
    <section className="case-accounting-card finance-month-controls" aria-label="查詢每月帳務">
      <form className="finance-month-filter" onSubmit={event => { event.preventDefault(); query(draft); }}>
        <label>起始月份<input type="month" required value={draft.start_month} onChange={event => setDraft({ ...draft, start_month: event.target.value })} /></label>
        <label>結束月份<input type="month" required value={draft.end_month} onChange={event => setDraft({ ...draft, end_month: event.target.value })} /></label>
        <label>案件類別<select value={draft.category} onChange={event => {
          const category = event.target.value;
          if (category === 'all' || category === 'subsidy' || category === 'non_citizen') setDraft({ ...draft, category });
        }}>{Object.entries(categories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
        <button type="submit" className="finance-btn-primary">查詢</button>
      </form>
      <div className="finance-month-controls-footer">
        <div className="finance-forecast-months" role="group" aria-label="快速區間">
          {presets.map(({ label, start_month, end_month }) => <button type="button" key={label}
            className="finance-btn-secondary" aria-pressed={range.start_month === start_month && range.end_month === end_month}
            onClick={() => query({ start_month, end_month, category: draft.category })}>{label}</button>)}
        </div>
        <small>{rangeLabel} · {categories[range.category]}{data && ` · 資料截至 ${data.as_of}`}</small>
      </div>
      {invalid && <p role="alert">{invalid}</p>}
    </section>
    {!singleMonth && data && <div className="finance-forecast-months monthly-period-pills" role="group" aria-label="月份">
      <button type="button" className="finance-btn-secondary" aria-pressed={!selectedMonth} onClick={() => setSelectedMonth(undefined)}>全部月份（區間合計）</button>
      {months.map(value => <button type="button" className="finance-btn-secondary" key={value}
        aria-pressed={selectedMonth === value} onClick={() => setSelectedMonth(value)}>{value}</button>)}
    </div>}
    {refreshing && <p role="status">{data ? '正在更新每月帳務…' : '正在載入每月帳務…'}</p>}
    {error && <p role="alert">{error} <button type="button" className="finance-btn-secondary" onClick={reload}>重試</button></p>}
    {data && <>
      <div className="monthly-flow-grid" aria-label="收支總覽">
        <FlowSummary direction="receivable" label={selectedMonth ?? rangeLabel} expected={total('expected_in_ntd')}
          remaining={total('remaining_in_ntd')} count={incoming.length} overdue={overdue} onSelect={() => setTab('receivable')} />
        <FlowSummary direction="payable" label={selectedMonth ?? rangeLabel} expected={total('expected_out_ntd')}
          remaining={total('remaining_out_ntd')} count={outgoing.length} overdue={0} onSelect={() => setTab('payable')} />
      </div>
      {priorOverdueCount > 0 && <div className="monthly-prior-overdue" role="status">
        另有前期（{selectedMonth ?? range.start_month} 以前）逾期未收 {priorOverdueCount} 筆（{financeMoney(priorOverdueAmount)}），未計入本期應收。
        <button type="button" className="finance-btn-secondary" onClick={includePriorOverdue}>拉進區間查看</button>
      </div>}
      {undatedItems.length > 0 && <p className="subsidy-refund-note">
        另有 {undatedItems.length} 筆（{financeMoney(data.undated_payable_ntd ?? 0)}）尚未確定撥款日的待付項目，未計入月份。
      </p>}
      <section className="case-accounting-card monthly-open-details" aria-label="未核銷帳務明細">
        <div className="finance-tab-bar" role="tablist" aria-label="未核銷收付款">
          {flowTabs.map(({ value, label }, index) => <button type="button" key={value} role="tab" id={`monthly-tab-${value}`}
            aria-selected={tab === value} aria-controls="monthly-open-panel" tabIndex={tab === value ? 0 : -1}
            onClick={() => setTab(value)} onKeyDown={event => {
              const next = event.key === 'Home' ? 0 : event.key === 'End' ? 1
                : event.key === 'ArrowLeft' || event.key === 'ArrowRight' ? 1 - index : undefined;
              if (next === undefined) return;
              event.preventDefault();
              const choice = flowTabs[next].value;
              setTab(choice);
              document.getElementById(`monthly-tab-${choice}`)?.focus();
            }}>{label}</button>)}
        </div>
        <div id="monthly-open-panel" role="tabpanel" aria-labelledby={`monthly-tab-${tab}`}>
          <div className="finance-month-controls-footer">
            {tab === 'payable' ? <div className="finance-forecast-months" role="group" aria-label="撥款帳戶">
              {accountOptions.map(value => <button type="button" className="finance-btn-secondary"
                key={value} aria-pressed={effectiveAccount === value} onClick={() => setAccount(value)}>
                {value === 'all' ? '全部' : value === 'unassigned' ? '未分配' : payoutName[value]}（{outgoing.filter(item =>
                  value === 'all' ? true : value === 'unassigned' ? item.payout_account == null : item.payout_account === value
                ).length}）
              </button>)}
            </div> : <div className="finance-forecast-months" role="group" aria-label="收款狀態">
              {([['all', '全部未收'], ['overdue', '已逾期'], ['not-overdue', '未到期／今日']] as const).map(([value, label]) =>
                <button type="button" className="finance-btn-secondary" key={value} aria-pressed={receiptFilter === value}
                  onClick={() => setReceiptFilter(value)}>{label}</button>)}
            </div>}
            {tab === 'payable'
              ? <small>顯示 {visibleItems.length} 筆・應付合計 {financeMoney(totalExpected(visibleItems))}・待付餘額 {financeMoney(totalRemaining(visibleItems))}</small>
              : <small>顯示 {visibleItems.length} 筆・待收合計 {financeMoney(totalRemaining(visibleItems))}</small>}
          </div>
          <OpenFlowTable items={visibleItems} direction={tab} asOf={asOf} onCase={onCase} />
          {tab === 'payable' && forecasts.length > 0 && <section aria-label="預估付款">
            <h3>月嫂付款預估（不計入正式應付）</h3>
            <small>預估合計 {financeMoney(totalExpected(forecasts))}</small>
            <OpenFlowTable items={forecasts} direction="payable" asOf={asOf} onCase={onCase} forecast />
          </section>}
        </div>
      </section>
    </>}
    {showPayablesModal && (
        <dialog
          ref={payablesDialog}
          aria-label="匯出應付帳款 Excel（會計十欄版）"
          className="finance-payables-dialog"
          onCancel={event => { event.preventDefault(); if (!payablesDownloading) setShowPayablesModal(false); }}
          onClick={e => { if (!payablesDownloading && e.target === e.currentTarget) setShowPayablesModal(false); }}
        >
          <div className="finance-modal-card finance-payables-modal">
            <div className="finance-modal-header">
              <h3>匯出應付帳款 Excel（會計十欄版）</h3>
              <p>依選定出款月份產出月嫂服務費、退款與差額沖帳清冊（標準十欄格式）。</p>
            </div>
            <div className="finance-modal-body" tabIndex={0} role="region" aria-label="出款月份及預檢結果">
              <label>
                選擇出款月份
                <input
                  type="month"
                  required
                  value={payablesTargetMonth}
                  onChange={e => setPayablesTargetMonth(e.target.value)}
                />
              </label>
              {months.length > 1 && (
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center', marginTop: 10 }}>
                  <span style={{ fontSize: '0.8rem', color: '#74593f' }}>目前查詢月份快速選擇：</span>
                  {months.map(month => (
                    <button
                      key={month}
                      type="button"
                      className="finance-btn-secondary"
                      style={{
                        padding: '4px 10px',
                        fontSize: '0.8rem',
                        borderRadius: 6,
                        backgroundColor: payablesTargetMonth === month ? '#fff0e8' : undefined,
                        borderColor: payablesTargetMonth === month ? '#ab482d' : undefined,
                        fontWeight: payablesTargetMonth === month ? 700 : 400
                      }}
                      onClick={() => setPayablesTargetMonth(month)}
                    >
                      {month}
                    </button>
                  ))}
                </div>
              )}
              <AccountsPayableExportPreflight month={payablesTargetMonth} revision={revision}
                onOpenCase={caseNo => { setShowPayablesModal(false); onCase(caseNo); }} onChanged={reload} />
            </div>
            <div className="finance-modal-actions">
              <button
                type="button"
                className="finance-btn-secondary"
                disabled={payablesDownloading}
                onClick={() => setShowPayablesModal(false)}
              >
                取消
              </button>
              <button
                type="button"
                className="finance-btn-primary"
                disabled={payablesDownloading || !payablesTargetMonth}
                onClick={() => void exportPayablesXlsx(payablesTargetMonth)}
              >
                {payablesDownloading ? '正在準備會計 Excel…' : '確認匯出 Excel'}
              </button>
            </div>
            {payablesDownloadNotice && <p role="alert" className="finance-payables-download-error">{payablesDownloadNotice}</p>}
          </div>
        </dialog>
      )}
    {!showPayablesModal && payablesDownloadNotice && <p role="status">{payablesDownloadNotice}</p>}
  </section>;
}
