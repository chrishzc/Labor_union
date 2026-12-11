import { useStaffIdentityLabels } from './StaffIdentityProvider';
import { taipeiDate } from '../shared/taipeiTime';
import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import { useAdminOperationsViews, useOperationsQuery } from '../pages/admin_operations_view_cache';
import { monthlyAccountingClient, type AccountingRange, type MonthlyAccountingReport } from '../api/finance_import/monthly_accounting_client';
import { financeMoney } from './FinanceReceiptsWorkspace';
import { AccountsPayableExportPreflight } from './AccountsPayableExportPreflight';
import { accountsPayableExportClient } from '../api/accounts_payable/accounts_payable_export_client';
import type { HistoricalPayableAuditItem } from '../api/accounts_payable/accounts_payable_query_schemas';
import { HistoricalPayableLookup } from './HistoricalPayableReview';
import './FinanceMonthlyAccounting.css';

type MonthRow = MonthlyAccountingReport['rows'][number];
type MonthlyItem = MonthRow['items'][number];
type AmountKey = 'expected_in_ntd' | 'remaining_in_ntd' | 'expected_out_ntd' | 'remaining_out_ntd' | 'cash_in_ntd' | 'cash_out_ntd';
type Basis = 'due' | 'cash';
type MonthlyTab = 'forecast' | Basis;
const tabs: { value: MonthlyTab; label: string }[] = [
  { value: 'forecast', label: '帳戶備款明細' },
  { value: 'due', label: '到期款進度' },
  { value: 'cash', label: '已核銷收付款' },
];
type MonthlyCache = ReturnType<typeof useAdminOperationsViews>['finance']['monthly'];
type MonthlyProps = {
  onCase: (caseNo: string) => void;
  onPayableReview?: (item: HistoricalPayableAuditItem) => void;
  initialRange?: AccountingRange;
  onRangeChange?: (range: AccountingRange) => void;
  revision?: number;
};
const cashColumns: [AmountKey, string][] = [['cash_in_ntd', '已核銷入款'], ['cash_out_ntd', '已核銷出款']];
const dueColumns: [AmountKey, string][] = [['expected_in_ntd', '應收'], ['remaining_in_ntd', '待收'], ['expected_out_ntd', '應付'], ['remaining_out_ntd', '待付']];
const categories = { all: '全部案件', subsidy: '僅市民補助案', non_citizen: '僅非市民自費案' };
const payoutName = { sinopac: '永豐', taishin: '台新' };

function offsetMonth(month: string, offset: number): string {
  const [year, number] = month.split('-').map(Number);
  return new Date(Date.UTC(year, number - 1 + offset, 1)).toISOString().slice(0, 7);
}

function defaultRange(): AccountingRange {
  const start_month = taipeiDate().slice(0, 7);
  return { start_month, end_month: start_month, category: 'all' };
}

function payableItems(row: MonthRow): MonthlyItem[] {
  return row.items.filter(item => item.direction === 'payable' && BigInt(item.remaining_ntd) > 0n);
}

function PayableDetails({ items, onCase, label }: {
  items: MonthlyItem[];
  label: string;
  onCase: MonthlyProps['onCase'];
}) {
  const staffIdentity = useStaffIdentityLabels();
  if (!items.length) return <p className="finance-state">這個月沒有待撥款項目。</p>;
  return <div className="finance-table-container">
    <table className="finance-table finance-forecast-detail-table" aria-label={label}>
      <thead><tr><th>案號／對象</th><th>撥款帳戶</th><th>用途</th><th>預計撥款日</th><th className="finance-num">需準備金額</th><th>操作</th></tr></thead>
      <tbody>{items.map(item => <tr key={`${item.case_no}:${item.identity}`}>
        <td>{item.case_no}<small>{staffIdentity.label(item.staff_id, item.party, item.staff_union_no)}</small></td>
        <td>{item.payout_account ? payoutName[item.payout_account] : '未分配'}</td>
        <td>{item.label}</td>
        <td>{item.due_date ?? '尚未排期'}</td>
        <td className="finance-num">{financeMoney(BigInt(item.remaining_ntd))}</td>
        <td><button type="button" className="finance-btn-secondary" onClick={() => onCase(item.case_no)}>查看案件</button></td>
      </tr>)}</tbody>
    </table>
  </div>;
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

function CategorySelect({ value, onChange }: {
  value: AccountingRange['category'];
  onChange: (value: AccountingRange['category']) => void;
}) {
  return <select value={value} onChange={event => {
    const category = event.target.value;
    if (category === 'all' || category === 'subsidy' || category === 'non_citizen') onChange(category);
  }}>
    {Object.entries(categories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
  </select>;
}

export function FinanceMonthlyAccounting({ onCase, onPayableReview, initialRange, onRangeChange, revision = 0 }: MonthlyProps) {
  const views = useAdminOperationsViews();
  const [range, setRange] = useState<AccountingRange>(() => initialRange ?? defaultRange());
  const [draft, setDraft] = useState(range);
  const [tab, setTab] = useState<MonthlyTab>('forecast');
  const [expandedMonth, setExpandedMonth] = useState<string>();
  const [detailMonths, setDetailMonths] = useState<Partial<Record<Basis, string>>>({});
  const [account, setAccount] = useState<'all' | keyof typeof payoutName>('all');
  const [invalid, setInvalid] = useState('');
  const [manualRefresh, setManualRefresh] = useState(0);
  const prevRevisionRef = useRef(revision);
  if (prevRevisionRef.current !== revision) {
    prevRevisionRef.current = revision;
    views.finance.monthly.invalidate();
  }
  const { data, error, refreshing } = useMonthlyReport(views.finance.monthly, range, revision + manualRefresh);
  const singleMonth = range.start_month === range.end_month;
  const rangeLabel = singleMonth ? range.start_month : `${range.start_month} ～ ${range.end_month}`;
  const months = data?.rows.map(row => row.month) ?? [];
  const forecastRows = data?.rows ?? [];
  const outgoing = forecastRows.reduce((sum, row) => sum + BigInt(row.remaining_out_ntd), 0n);
  const sinopacOut = forecastRows.reduce((sum, row) => sum + BigInt(row.sinopac_out_ntd ?? 0), 0n);
  const taishinOut = forecastRows.reduce((sum, row) => sum + BigInt(row.taishin_out_ntd ?? 0), 0n);
  const unclassifiedOut = outgoing - sinopacOut - taishinOut;
  const payableCount = forecastRows.reduce((sum, row) => sum + payableItems(row).length, 0);
  const undatedItems = data?.undated_items ?? [];
  const activeMonth = forecastRows.find(row => row.month === range.start_month);
  const filteredItems = activeMonth
    ? payableItems(activeMonth).filter(item => account === 'all' || item.payout_account === account)
    : [];
  const currentMonth = taipeiDate().slice(0, 7);
  const previousMonth = offsetMonth(currentMonth, -1);
  const presets = [
    { label: '本月', start_month: currentMonth, end_month: currentMonth },
    { label: '上個月', start_month: previousMonth, end_month: previousMonth },
    { label: '近三個月', start_month: currentMonth, end_month: offsetMonth(currentMonth, 2) },
  ];

  const [payablesDownloading, setPayablesDownloading] = useState(false);
  const [payablesDownloadNotice, setPayablesDownloadNotice] = useState('');
  const [showPayablesModal, setShowPayablesModal] = useState(false);
  const [payablesTargetMonth, setPayablesTargetMonth] = useState(range.start_month);
  const payablesDownloadRequest = useRef<AbortController | null>(null);
  useEffect(() => () => payablesDownloadRequest.current?.abort(), []);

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
    if (rangeKey(next) === rangeKey(range)) {
      reload();
      return;
    }
    setRange(next);
    setExpandedMonth(undefined);
    setDetailMonths({});
    setAccount('all');
    onRangeChange?.(next);
  }

  function openPayablesExport() {
    setPayablesTargetMonth(expandedMonth ?? range.start_month);
    setShowPayablesModal(true);
  }

  async function exportPayablesXlsx(month = payablesTargetMonth) {
    const controller = new AbortController(); payablesDownloadRequest.current = controller; setPayablesDownloading(true); setPayablesDownloadNotice('');
    try { const artifact = await accountsPayableExportClient.download(month, controller.signal); if (controller.signal.aborted) return; const url = URL.createObjectURL(artifact.blob), link = document.createElement('a'); link.href = url; link.download = artifact.filename; document.body.appendChild(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000); setPayablesDownloadNotice(`已送出下載：${artifact.filename}`); setShowPayablesModal(false); }
    catch { if (!controller.signal.aborted) setPayablesDownloadNotice('下載應付帳款 Excel 失敗，請確認登入與付款資料後重試。'); }
    finally { if (!controller.signal.aborted) setPayablesDownloading(false); }
  }

  return <section className="finance-monthly" aria-label="每月帳務">
    <div className="finance-section-heading"><h2>每月帳務</h2></div>
    <section className="case-accounting-card finance-month-controls" aria-label="查詢每月帳務">
      <form className="finance-month-filter" onSubmit={event => { event.preventDefault(); query(draft); }}>
        <label>起始月份<input type="month" required value={draft.start_month}
          onChange={event => setDraft({ ...draft, start_month: event.target.value })} /></label>
        <label>結束月份<input type="month" required value={draft.end_month}
          onChange={event => setDraft({ ...draft, end_month: event.target.value })} /></label>
        <label>案件類別<CategorySelect value={draft.category}
          onChange={category => setDraft({ ...draft, category })} /></label>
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
    {refreshing && <p role="status">{data ? '正在更新備款資料…' : '正在載入每月帳務…'}</p>}
    {error && <p role="alert">{error} <button type="button" className="finance-btn-secondary" onClick={reload}>重試</button></p>}
    {data && <div className="case-accounting-summary finance-forecast-summary" aria-label={`${rangeLabel} 備款摘要`}>
      <article className="finance-forecast-total">
        <span>{rangeLabel} 總計需準備</span>
        <strong>{financeMoney(outgoing)}</strong>
        <small>待撥款 {payableCount} 筆</small>
      </article>
      <article>
        <span>永豐帳戶需準備</span>
        <strong>{financeMoney(sinopacOut)}</strong>
        <small>自付段／非市民／一般退費</small>
      </article>
      <article>
        <span>台新帳戶需準備</span>
        <strong>{financeMoney(taishinOut)}</strong>
        <small>補助轉交月嫂／退先墊</small>
      </article>
    </div>}
    {unclassifiedOut > 0n && <p className="finance-scope-note">
      另有 {financeMoney(unclassifiedOut)} 的待付未分配出款銀行，不列入永豐或台新備款。
    </p>}
    {undatedItems.length > 0 && <details className="case-accounting-card finance-forecast-disclosure">
      <summary>另有 {undatedItems.length} 筆（{financeMoney(BigInt(data?.undated_payable_ntd ?? 0))}）尚未確定撥款日的待付項目，未計入上方月份，點擊展開明細表</summary>
      <PayableDetails items={undatedItems} label="未排期應付明細" onCase={onCase} />
    </details>}
    <div className="finance-tab-bar" role="tablist" aria-label="每月帳務口徑">
      {tabs.map(({ value, label }, index) => <button type="button" role="tab" key={value}
        id={`monthly-basis-${value}`} aria-controls={`monthly-panel-${value}`} aria-selected={tab === value}
        tabIndex={tab === value ? 0 : -1} onClick={() => setTab(value)} onKeyDown={event => {
          const nextIndex = { ArrowLeft: (index + tabs.length - 1) % tabs.length, ArrowRight: (index + 1) % tabs.length,
            Home: 0, End: tabs.length - 1 }[event.key];
          if (nextIndex === undefined) return;
          event.preventDefault();
          const next = tabs[nextIndex].value;
          setTab(next);
          document.getElementById(`monthly-basis-${next}`)?.focus();
        }}>{label}</button>)}
    </div>
    {tab === 'forecast' ? <section id="monthly-panel-forecast" role="tabpanel" className="case-accounting-card finance-forecast-list" aria-labelledby="monthly-basis-forecast">
      <div className="finance-section-heading">
        <h3 id="finance-forecast-table-title">{singleMonth ? `${range.start_month} 待撥款明細` : '各月帳戶備款一覽表'}</h3>
        <div className="finance-heading-actions">
          <button type="button" className="finance-btn-secondary" data-control-id="finance.accounts-payable.export-xlsx"
            disabled={payablesDownloading} onClick={openPayablesExport}>
            {payablesDownloading ? '正在準備會計 Excel…' : '匯出應付帳款 Excel（會計十欄版）'}
          </button>
        </div>
      </div>
      {data && singleMonth && <>
        <div className="finance-month-controls-footer">
          <div className="finance-forecast-months" role="group" aria-label="撥款帳戶">
            {(['all', 'sinopac', 'taishin'] as const).map(value =>
              <button type="button" className="finance-btn-secondary" key={value} aria-pressed={account === value}
                onClick={() => setAccount(value)}>{value === 'all' ? '全部' : payoutName[value]}</button>)}
          </div>
          <small>小計 {filteredItems.length} 筆 · {financeMoney(filteredItems.reduce((sum, item) => sum + BigInt(item.remaining_ntd), 0n))}</small>
        </div>
        <PayableDetails items={filteredItems} label={`${range.start_month} 待付明細`} onCase={onCase} />
      </>}
      {!singleMonth && forecastRows.length > 0 && <div className="finance-table-container">
        <table className="finance-table finance-forecast-table" aria-labelledby="finance-forecast-table-title">
          <thead><tr><th>撥款月份</th><th className="finance-num">永豐需準備</th><th className="finance-num">台新需準備</th><th className="finance-num">合計需準備</th><th>明細</th></tr></thead>
          <tbody>{forecastRows.map(row => <Fragment key={row.month}>
            <tr>
              <th scope="row">{row.month}</th>
              <td className="finance-num">{financeMoney(BigInt(row.sinopac_out_ntd ?? 0))}</td>
              <td className="finance-num">{financeMoney(BigInt(row.taishin_out_ntd ?? 0))}</td>
              <td className="finance-num"><strong>{financeMoney(BigInt(row.remaining_out_ntd))}</strong></td>
              <td><button type="button" className="finance-btn-secondary" aria-expanded={expandedMonth === row.month}
                aria-label={`${expandedMonth === row.month ? '收合' : '查看'} ${row.month} 待付明細`}
                onClick={() => setExpandedMonth(expandedMonth === row.month ? undefined : row.month)}>{expandedMonth === row.month ? '收合' : '查看'}</button></td>
            </tr>
            {expandedMonth === row.month && <tr><td colSpan={5}>
              <PayableDetails items={payableItems(row)} label={`${row.month} 待付明細`} onCase={onCase} />
            </td></tr>}
          </Fragment>)}</tbody>
          <tfoot><tr><th scope="row">區間合計</th>
            <td className="finance-num">{financeMoney(sinopacOut)}</td>
            <td className="finance-num">{financeMoney(taishinOut)}</td>
            <td className="finance-num">{financeMoney(outgoing)}</td><td />
          </tr></tfoot>
        </table>
      </div>}
      {data && !singleMonth && forecastRows.length === 0 && <p className="finance-state">所選月份沒有備款資料。</p>}
    </section> : <MonthlyProgress basis={tab} data={data} range={range}
      expanded={detailMonths[tab] ?? (singleMonth ? range.start_month : '')}
      setExpanded={month => setDetailMonths(previous => ({ ...previous, [tab]: month }))}
      revision={revision} onCase={onCase} onPayableReview={onPayableReview} />}
    {showPayablesModal && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="payables-modal-title"
          className="finance-modal-backdrop"
          onClick={e => { if (e.target === e.currentTarget) setShowPayablesModal(false); }}
        >
          <div className="finance-modal-card">
            <div className="finance-modal-header">
              <h3 id="payables-modal-title">匯出應付帳款 Excel（會計十欄版）</h3>
              <p>依選定出款月份產出月嫂服務費、退款與差額沖帳清冊（標準十欄格式）。</p>
            </div>
            <div className="finance-modal-body">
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
          </div>
        </div>
      )}
    {payablesDownloadNotice && <p role="status">{payablesDownloadNotice}</p>}
  </section>;
}

function MonthlyProgress({ basis, data, range, expanded, setExpanded, revision, onCase, onPayableReview }: {
  basis: Basis;
  data: MonthlyAccountingReport | undefined;
  range: AccountingRange;
  expanded: string;
  setExpanded: (month: string) => void;
  revision: number;
  onCase: MonthlyProps['onCase'];
  onPayableReview: MonthlyProps['onPayableReview'];
}) {
  const [download, setDownload] = useState('');
  const [downloading, setDownloading] = useState(false);
  const downloadRequest = useRef<AbortController | null>(null);
  useEffect(() => () => downloadRequest.current?.abort(), []);
  const total = (key: AmountKey) => data?.rows.reduce((sum, row) => sum + BigInt(row[key] ?? 0), 0n) ?? 0n;
  const cashUnavailable = basis === 'cash' && Boolean(data?.cash_unavailable_reason);
  const hasData = !cashUnavailable && (data?.rows.some(row => basis === 'due' ? row.items.length > 0 : row.bank_facts.length > 0) ?? false);

  async function exportReport() {
    const controller = new AbortController(); downloadRequest.current = controller; setDownloading(true); setDownload('');
    try { const blob = await monthlyAccountingClient.download(range, basis, controller.signal); if (controller.signal.aborted) return; const url = URL.createObjectURL(blob), link = document.createElement('a'); link.href = url; link.download = `每月帳務-${range.start_month}-${range.end_month}-${basis}.xlsx`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); setDownload('已送出下載。'); }
    catch { if (!controller.signal.aborted) setDownload('下載失敗，請確認登入與月份資料後重試。'); }
    finally { if (!controller.signal.aborted) setDownloading(false); }
  }
  const staffIdentity = useStaffIdentityLabels();
  function details(row: MonthRow) { return <section className="finance-month-details" aria-label={`${row.month}明細`}><h4>{row.month} · {basis === 'due' ? '到期款項明細' : '銀行收付明細'}</h4><div className="finance-table-container">{basis === 'due' ? <table className="finance-table"><thead><tr><th>案件／對象</th><th>款項</th><th>到期日</th><th className="finance-num">應收／應付</th><th className="finance-num">已收／已付</th><th className="finance-num">其他處理</th><th className="finance-num">待收／待付</th><th>日期進度</th><th>操作</th></tr></thead><tbody>{row.items.map(item => <tr key={`${item.case_no}:${item.identity}`}><td><button type="button" className="finance-btn-link" onClick={() => onCase(item.case_no)}>{item.case_no}</button><small>{staffIdentity.label(item.staff_id, item.party, item.staff_union_no)}</small></td><td>{item.direction === 'receivable' ? '收' : '付'} · {item.label}{item.payout_account && <small>{payoutName[item.payout_account]}</small>}</td><td>{item.due_date}</td><td className="finance-num">{financeMoney(item.expected_ntd)}</td><td className="finance-num">{financeMoney(item.actual_ntd)}</td><td className="finance-num">{financeMoney(item.noncash_ntd)}</td><td className="finance-num">{financeMoney(item.remaining_ntd)}</td><td>{item.remaining_ntd===0?(item.direction==='receivable'?'已收齊':'已付清'):!item.due_date?'日期待確認':item.due_date<data!.as_of?'逾期待處理':item.due_date===data!.as_of?'今日到期':'未到期'}</td><td><button type="button" className="finance-btn-secondary" onClick={()=>onCase(item.case_no)}>處理案件</button></td></tr>)}</tbody></table> : <table className="finance-table"><thead><tr><th>銀行收付日</th><th>案件／期間關聯</th><th>來源識別</th><th>銀行／用途</th><th className="finance-num">已核銷入款</th><th className="finance-num">已核銷出款</th></tr></thead><tbody>{row.bank_facts.map(bank => <tr key={bank.identity}><td>{bank.occurred_on}</td><td>{bank.cases.map(caseNo=><button key={caseNo} type="button" className="finance-btn-link" onClick={()=>onCase(caseNo)}>{caseNo}</button>)}</td><td>{bank.identity}</td><td>{{sinopac:'永豐',taishin:'台新'}[bank.bank??'']??'來源待確認'} · {bank.cash_flow?{C:'客戶入款',G:'政府入款',PS:'付月嫂',PT:'轉交月嫂',RS:'一般退客戶',RT:'退先墊補助'}[bank.cash_flow]:'用途待確認'}</td><td className="finance-num">{bank.direction === 'in' ? financeMoney(bank.amount_ntd) : '—'}</td><td className="finance-num">{bank.direction === 'out' ? financeMoney(bank.amount_ntd) : '—'}</td></tr>)}</tbody></table>}</div></section>; }
  return <div className="finance-monthly-progress" id={`monthly-panel-${basis}`} role="tabpanel" aria-labelledby={`monthly-basis-${basis}`}>
    {data && <>{hasData && <div className={`case-accounting-summary finance-month-summary finance-month-summary-${basis}`}>{basis === 'due' ? <>{(['in', 'out'] as const).map(direction => <article key={direction}><span>{direction === 'in' ? '到期應收' : '到期應付'}</span><strong>{financeMoney(total(direction === 'in' ? 'expected_in_ntd' : 'expected_out_ntd'))}</strong><small>{direction === 'in' ? '待收' : '待付'} {financeMoney(total(direction === 'in' ? 'remaining_in_ntd' : 'remaining_out_ntd'))}</small></article>)}</> : ([['已核銷入款', total('cash_in_ntd')], ['已核銷出款', total('cash_out_ntd')]] as const).map(([label, value]) => <article key={label}><span>{label}</span><strong>{financeMoney(value)}</strong></article>)}</div>}
      <div className="case-accounting-card"><div className="finance-section-heading"><h3>{basis === 'due' ? '每月到期款進度' : '每月已核銷收付款'}</h3><div className="finance-heading-actions"><button type="button" className="finance-btn-secondary" disabled={!hasData || downloading} onClick={() => void exportReport()}>下載每月摘要 Excel</button></div></div>{cashUnavailable ? <p className="finance-scope-note" role="status">部分銀行款同時關聯統計範圍內與範圍外的案件，尚無各案正式分配金額，無法正確拆分已核銷收付款。到期款進度仍可查閱。</p> : hasData ? <div className="finance-table-container"><table className="finance-table finance-month-table"><thead><tr><th>月份</th>{basis === 'due' ? dueColumns.map(([key, label]) => <th key={key}>{label}</th>) : <>{cashColumns.map(([key,label])=><th key={key}>{label}</th>)}</>}<th>查閱</th></tr></thead><tbody>{data.rows.map(row => <Fragment key={row.month}><tr><th scope="row">{row.month}</th>{basis === 'due' ? dueColumns.map(([key]) => <td key={key}>{financeMoney(row[key] ?? null)}</td>) : <>{cashColumns.map(([key])=><td key={key}>{financeMoney(row[key] ?? null)}</td>)}</>}<td><button type="button" className="finance-btn-secondary" aria-expanded={expanded === row.month} onClick={() => setExpanded(expanded === row.month ? '' : row.month)}>{expanded === row.month ? '收合' : '展開'}明細</button></td></tr>{expanded === row.month && <tr><td colSpan={basis === 'due' ? dueColumns.length + 2 : 4}>{details(row)}</td></tr>}</Fragment>)}</tbody><tfoot><tr><th>所選月份合計</th>{basis === 'due' ? dueColumns.map(([key]) => <td key={key}>{financeMoney(total(key))}</td>) : <>{cashColumns.map(([key])=><td key={key}>{financeMoney(total(key))}</td>)}</>}<td /></tr></tfoot></table></div> : <p className="finance-state">所選月份沒有資料，請調整月份或案件類別。</p>}</div>
      <p className="finance-scope-note">{basis === 'due' ? '到期款進度含客戶應收、薪資及客戶退款；已收／已付為目前進度，可能在其他月份收付。政府整期待收請由「政府補助／代墊回收」查閱。' : '依銀行交易日歸月，不以核銷操作日歸月；未核對銀行交易不計入已核銷金額。政府整期銀行款只計一次，代墊回收不重複列為收入。'} 歷史人工核銷案件 {data.excluded_cases.length} 案不計入金額；另有 {data.undated_item_count} 筆未定到期日款項未分入月份。</p>
      {basis === 'cash' && <section className="case-accounting-card" aria-label="按確認月份認列差額"><h3>差額認列 · 依確認處理月份</h3><p>依人員實際確認處理月份列示；與原到期月份及銀行收付月份分開，不重複列為現金收支。</p>{data.recognition_unavailable_reason?<p role="status">部分差額關聯統計範圍外案件，尚缺正式分配金額，無法正確拆分。</p>:data.recognitions?.length?<div className="finance-table-container"><table className="finance-table"><thead><tr><th>確認月份</th><th>處理方式</th><th className="finance-num">認列金額</th></tr></thead><tbody>{Object.values((data.recognitions??[]).reduce<Record<string,{month:string;action:string;amount:bigint}>>((groups,event)=>{const month=event.confirmed_on.slice(0,7);const key=month+':'+event.action;const row=groups[key]??{month,action:event.action,amount:0n};row.amount+=BigInt(event.amount_ntd);groups[key]=row;return groups;},{})).map(row=><tr key={row.month+row.action}><td>{row.month}</td><td>{{loss:'確認收不回，記錄損失',reduce_service_fee:'同意減收服務費',union_bank_fee:'由工會負擔手續費',absorb_overpayment:'工會承擔超付款，不再追回',cancellation_fee_revenue:'取消違約金營收',cancellation_fee_reversal:'取消違約金營收沖正'}[row.action]??row.action}</td><td className="finance-num">{financeMoney(row.action==='cancellation_fee_reversal'?-row.amount:row.amount)}</td></tr>)}</tbody></table></div>:<p>所選月份尚無差額認列。</p>}</section>}
    </>}{basis === 'cash' && onPayableReview && <HistoricalPayableLookup month={range.start_month} revision={revision} onCase={onPayableReview} />}{download && <p role="status">{download}</p>}</div>;
}
