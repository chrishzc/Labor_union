import { taipeiDate } from '../shared/taipeiTime';
import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import { useAdminOperationsViews, useOperationsQuery } from '../pages/admin_operations_view_cache';
import { monthlyAccountingClient, type AccountingRange, type MonthlyAccountingReport } from '../api/finance_import/monthly_accounting_client';
import { financeMoney } from './FinanceReceiptsWorkspace';
import { accountsPayableExportClient } from '../api/accounts_payable/accounts_payable_export_client';
import type { HistoricalPayableAuditItem } from '../api/accounts_payable/accounts_payable_query_schemas';
import { HistoricalPayableLookup } from './HistoricalPayableReview';
import './FinanceMonthlyAccounting.css';

type MonthRow = MonthlyAccountingReport['rows'][number];
type AmountKey = 'expected_in_ntd' | 'received_ntd' | 'remaining_in_ntd' | 'expected_out_ntd' | 'paid_ntd' | 'remaining_out_ntd' | 'cash_in_ntd' | 'cash_out_ntd' | 'other_in_ntd' | 'other_out_ntd' | 'sinopac_out_ntd' | 'taishin_out_ntd';
const cashColumns: [AmountKey, string][] = [['cash_in_ntd', '已核銷入款'], ['cash_out_ntd', '已核銷出款']];
const categories = { subsidy: '補助案件', non_citizen: '非市民案件', all: '全部案件' };
const monthNow = () => taipeiDate().slice(0, 7);
const dueColumns: [AmountKey, string][] = [['expected_in_ntd', '應收'], ['remaining_in_ntd', '待收'], ['expected_out_ntd', '應付'], ['remaining_out_ntd', '待付']];
const fundingColumns: [AmountKey, string][] = [['sinopac_out_ntd', '永豐備款'], ['taishin_out_ntd', '台新備款']];
const payoutName = {sinopac:'永豐',taishin:'台新'};

export function FinanceMonthlyAccounting({ onCase, onPayableReview, initialRange, onRangeChange, revision = 0 }: { onCase: (caseNo: string) => void; onPayableReview?: (item: HistoricalPayableAuditItem) => void; initialRange?:AccountingRange; onRangeChange?:(range:AccountingRange)=>void; revision?: number }) {
  const views = useAdminOperationsViews();
  const [draft, setDraft] = useState<AccountingRange>(() => initialRange??({ start_month: monthNow(), end_month: monthNow(), category: 'subsidy' }));
  const [range, setRange] = useState(draft);
  const [basis, setBasis] = useState<'due' | 'cash'>('due');
  const [invalid, setInvalid] = useState('');
  const [expansions,setExpansions]=useState({due:'',cash:''});
  const expanded=expansions[basis];
  const setExpanded=(month:string)=>setExpansions(previous=>({...previous,[basis]:month}));
  const [download, setDownload] = useState('');
  const [downloading, setDownloading] = useState(false);
  const [manualRefresh, setManualRefresh] = useState(0);
  const prevRevisionRef = useRef(revision);
  const downloadRequest = useRef<AbortController | null>(null);
  const [payablesDownloading, setPayablesDownloading] = useState(false);
  const [payablesDownloadNotice, setPayablesDownloadNotice] = useState('');
  const [showPayablesModal, setShowPayablesModal] = useState(false);
  const [payablesTargetMonth, setPayablesTargetMonth] = useState(range.start_month);
  const payablesDownloadRequest = useRef<AbortController | null>(null);
  useEffect(() => () => payablesDownloadRequest.current?.abort(), []);
  useEffect(() => () => downloadRequest.current?.abort(), []);
  if (prevRevisionRef.current !== revision) {
    prevRevisionRef.current = revision;
    views.finance.monthly.invalidate();
  }
  const queryKey = JSON.stringify(range);
  const read = useCallback((signal: AbortSignal) => monthlyAccountingClient.query(range, signal), [range]);
  const { snapshot, status } = useOperationsQuery({
    cache: views.finance.monthly,
    queryKey,
    read,
    refreshKey: revision + manualRefresh,
  });
  const refreshing = status.kind === 'loading';
  const state: { data?: MonthlyAccountingReport; error?: string } = {
    data: snapshot?.data,
    error: status.kind === 'failed'
      ? (status.error instanceof Error ? status.error.message : '月份資料暫時無法取得，請重新查詢。')
      : undefined,
  };
  const data = !invalid ? state.data : undefined;
  const total = (key: AmountKey) => data?.rows.reduce((sum, row) => sum + BigInt(row[key] ?? 0), 0n) ?? 0n;
  const hasFundingBreakdown = data?.rows.some(row => row.sinopac_out_ntd !== undefined && row.taishin_out_ntd !== undefined) ?? false;
  const shownDueColumns = hasFundingBreakdown ? [...dueColumns, ...fundingColumns] : dueColumns;
  const unclassifiedOut = total('remaining_out_ntd')-total('sinopac_out_ntd')-total('taishin_out_ntd');
  const cashUnavailable = basis === 'cash' && Boolean(data?.cash_unavailable_reason);
  const hasData = !cashUnavailable && (data?.rows.some(row => basis === 'due' ? row.items.length > 0 : row.bank_facts.length > 0) ?? false);
  function query(next = draft) { if (!next.start_month || !next.end_month || next.start_month > next.end_month) { setInvalid('起始月份不可晚於結束月份。'); return; } setInvalid(''); setDownload(''); setExpansions({due:'',cash:''}); if (next.start_month === range.start_month && next.end_month === range.end_month && next.category === range.category) { views.finance.monthly.invalidate(); setManualRefresh(v => v + 1); } setRange({ ...next }); onRangeChange?.({...next}); }
  function quick(unit: 'month' | 'quarter' | 'year') { const [year, month] = taipeiDate().split('-').map(Number); const first = unit === 'year' ? 1 : unit === 'quarter' ? Math.floor((month - 1) / 3) * 3 + 1 : month; const last = unit === 'year' ? 12 : unit === 'quarter' ? first + 2 : first; const next = { ...draft, start_month: `${year}-${String(first).padStart(2, '0')}`, end_month: `${year}-${String(last).padStart(2, '0')}` }; setDraft(next); query(next); }
  async function exportPayablesXlsx(month = payablesTargetMonth) {
    const controller = new AbortController(); payablesDownloadRequest.current = controller; setPayablesDownloading(true); setPayablesDownloadNotice('');
    try { const artifact = await accountsPayableExportClient.download(month, controller.signal); if (controller.signal.aborted) return; const url = URL.createObjectURL(artifact.blob), link = document.createElement('a'); link.href = url; link.download = artifact.filename; document.body.appendChild(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000); setPayablesDownloadNotice(`已送出下載：${artifact.filename}`); setShowPayablesModal(false); }
    catch { if (!controller.signal.aborted) setPayablesDownloadNotice('下載應付帳款 Excel 失敗，請確認登入與付款資料後重試。'); }
    finally { if (!controller.signal.aborted) setPayablesDownloading(false); }
  }
  async function exportReport() {
    const controller = new AbortController(); downloadRequest.current = controller; setDownloading(true); setDownload('');
    try { const blob = await monthlyAccountingClient.download(range, basis, controller.signal); if (controller.signal.aborted) return; const url = URL.createObjectURL(blob), link = document.createElement('a'); link.href = url; link.download = `每月帳務-${range.start_month}-${range.end_month}-${basis}.xlsx`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); setDownload('已送出下載。'); }
    catch { if (!controller.signal.aborted) setDownload('下載失敗，請確認登入與月份資料後重試。'); }
    finally { if (!controller.signal.aborted) setDownloading(false); }
  }
  function details(row: MonthRow) { return <section className="finance-month-details" aria-label={`${row.month}明細`}><h4>{row.month} · {basis === 'due' ? '到期款項明細' : '銀行收付明細'}</h4><div className="finance-table-container">{basis === 'due' ? <table className="finance-table"><thead><tr><th>案件／對象</th><th>款項</th><th>到期日</th><th className="finance-num">應收／應付</th><th className="finance-num">已收／已付</th><th className="finance-num">其他處理</th><th className="finance-num">待收／待付</th><th>日期進度</th><th>操作</th></tr></thead><tbody>{row.items.map(item => <tr key={`${item.case_no}:${item.identity}`}><td><button type="button" className="finance-btn-link" onClick={() => onCase(item.case_no)}>{item.case_no}</button><small>{item.party}</small></td><td>{item.direction === 'receivable' ? '收' : '付'} · {item.label}{item.payout_account && <small>{payoutName[item.payout_account]}</small>}</td><td>{item.due_date}</td><td className="finance-num">{financeMoney(item.expected_ntd)}</td><td className="finance-num">{financeMoney(item.actual_ntd)}</td><td className="finance-num">{financeMoney(item.noncash_ntd)}</td><td className="finance-num">{financeMoney(item.remaining_ntd)}</td><td>{item.remaining_ntd===0?(item.direction==='receivable'?'已收齊':'已付清'):!item.due_date?'日期待確認':item.due_date<data!.as_of?'逾期待處理':item.due_date===data!.as_of?'今日到期':'未到期'}</td><td><button type="button" className="finance-btn-secondary" onClick={()=>onCase(item.case_no)}>處理案件</button></td></tr>)}</tbody></table> : <table className="finance-table"><thead><tr><th>銀行收付日</th><th>案件／期間關聯</th><th>來源識別</th><th>銀行／用途</th><th className="finance-num">已核銷入款</th><th className="finance-num">已核銷出款</th></tr></thead><tbody>{row.bank_facts.map(bank => <tr key={bank.identity}><td>{bank.occurred_on}</td><td>{bank.cases.map(caseNo=><button key={caseNo} type="button" className="finance-btn-link" onClick={()=>onCase(caseNo)}>{caseNo}</button>)}</td><td>{bank.identity}</td><td>{{sinopac:'永豐',taishin:'台新'}[bank.bank??'']??'來源待確認'} · {bank.cash_flow?{C:'客戶入款',G:'政府入款',PS:'付月嫂',PT:'轉交月嫂',RS:'一般退客戶',RT:'退先墊補助'}[bank.cash_flow]:'用途待確認'}</td><td className="finance-num">{bank.direction === 'in' ? financeMoney(bank.amount_ntd) : '—'}</td><td className="finance-num">{bank.direction === 'out' ? financeMoney(bank.amount_ntd) : '—'}</td></tr>)}</tbody></table>}</div></section>; }
  return <section className="finance-monthly" aria-label="每月帳務"><div className="finance-section-heading"><div><h2>每月帳務狀況</h2><p>按交易月份查看已核銷收付款，按原到期月份追蹤目前餘額；處理案件時共用右側抽屜。</p></div></div>
    <form className="case-accounting-card finance-month-filter" onSubmit={event => { event.preventDefault(); query(); }}><label>起始月份<input type="month" required value={draft.start_month} onChange={event => setDraft({ ...draft, start_month: event.target.value })} /></label><label>結束月份<input type="month" required value={draft.end_month} onChange={event => setDraft({ ...draft, end_month: event.target.value })} /></label><label>案件類別<select value={draft.category} onChange={event => setDraft({ ...draft, category: event.target.value as AccountingRange['category'] })}>{Object.entries(categories).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label><button className="finance-btn-primary">查詢</button><div className="finance-month-quick">快速選擇{(['month', 'quarter', 'year'] as const).map((unit, index) => <button key={unit} type="button" className="finance-btn-secondary" onClick={() => quick(unit)}>{['本月', '本季', '本年'][index]}</button>)}</div></form>
    <div className="finance-tab-bar" role="tablist" aria-label="每月帳務口徑">{(['due', 'cash'] as const).map((value, index) => <button key={value} type="button" role="tab" id={`monthly-basis-${value}`} aria-controls="monthly-accounting-output" aria-selected={basis === value} tabIndex={basis === value ? 0 : -1} onClick={() => { setBasis(value); }} onKeyDown={event => { if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return; event.preventDefault(); const next = event.key === 'Home' ? 'due' : event.key === 'End' ? 'cash' : index ? 'due' : 'cash'; setBasis(next); document.getElementById(`monthly-basis-${next}`)?.focus(); }}>{value === 'due' ? '到期款進度' : '已核銷收付款'}</button>)}</div>
    {refreshing&&state.data&&<p role="status">正在更新正式帳務，保留目前月份與展開位置…</p>}{invalid && <p role="alert">{invalid}</p>}{!invalid && state.error && <p role="alert">{state.error}</p>}{!invalid && !state.data && !state.error && <p role="status">正在載入每月帳務…</p>}
    {data && <div id="monthly-accounting-output" role="tabpanel" aria-labelledby={`monthly-basis-${basis}`}><p>{data.start_month} — {data.end_month} · {categories[data.category]} · 資料截至 {data.as_of}</p>{hasData && <div className={`case-accounting-summary finance-month-summary finance-month-summary-${basis}`}>{basis === 'due' ? <>{(['in', 'out'] as const).map(direction => <article key={direction}><span>{direction === 'in' ? '到期應收' : '到期應付'}</span><strong>{financeMoney(total(direction === 'in' ? 'expected_in_ntd' : 'expected_out_ntd'))}</strong><small>{direction === 'in' ? '待收' : '待付'} {financeMoney(total(direction === 'in' ? 'remaining_in_ntd' : 'remaining_out_ntd'))}</small></article>)}</> : ([['已核銷入款', total('cash_in_ntd')], ['已核銷出款', total('cash_out_ntd')]] as const).map(([label, value]) => <article key={label}><span>{label}</span><strong>{financeMoney(value)}</strong></article>)}</div>}
      <div className="case-accounting-card"><div className="finance-section-heading"><h3>{basis === 'due' ? '每月到期款進度' : '每月已核銷收付款'}</h3><div className="finance-heading-actions"><button type="button" className="finance-btn-secondary" disabled={!hasData || downloading} onClick={() => void exportReport()}>下載每月摘要 Excel</button><button type="button" className="finance-btn-secondary" data-control-id="finance.accounts-payable.export-xlsx" disabled={payablesDownloading} onClick={() => { setPayablesTargetMonth(range.start_month); setShowPayablesModal(true); }}>{payablesDownloading ? '正在準備會計 Excel…' : '匯出應付帳款 Excel（會計十欄版）'}</button></div></div>{cashUnavailable ? <p className="finance-scope-note" role="status">部分銀行款同時關聯統計範圍內與範圍外的案件，尚無各案正式分配金額，無法正確拆分已核銷收付款。到期款進度仍可查閱。</p> : hasData ? <div className="finance-table-container"><table className="finance-table finance-month-table"><thead><tr><th>月份</th>{basis === 'due' ? shownDueColumns.map(([key, label]) => <th key={key}>{label}</th>) : <>{cashColumns.map(([key,label])=><th key={key}>{label}</th>)}</>}<th>查閱</th></tr></thead><tbody>{data.rows.map(row => <Fragment key={row.month}><tr><th scope="row">{row.month}</th>{basis === 'due' ? shownDueColumns.map(([key]) => <td key={key}>{financeMoney(row[key] ?? null)}</td>) : <>{cashColumns.map(([key])=><td key={key}>{financeMoney(row[key] ?? null)}</td>)}</>}<td><button type="button" className="finance-btn-secondary" aria-expanded={expanded === row.month} onClick={() => setExpanded(expanded === row.month ? '' : row.month)}>{expanded === row.month ? '收合' : '展開'}明細</button></td></tr>{expanded === row.month && <tr><td colSpan={basis === 'due' ? shownDueColumns.length + 2 : 4}>{details(row)}</td></tr>}</Fragment>)}</tbody><tfoot><tr><th>所選月份合計</th>{basis === 'due' ? shownDueColumns.map(([key]) => <td key={key}>{financeMoney(total(key))}</td>) : <>{cashColumns.map(([key])=><td key={key}>{financeMoney(total(key))}</td>)}</>}<td /></tr></tfoot></table></div> : <p className="finance-state">所選月份沒有資料，請調整月份或案件類別。</p>}</div>
      <p className="finance-scope-note">{basis === 'due' ? '到期款進度含客戶應收、薪資及客戶退款；已收／已付為目前進度，可能在其他月份收付。政府整期待收請由「政府補助／代墊回收」查閱。' : '依銀行交易日歸月，不以核銷操作日歸月；未核對銀行交易不計入已核銷金額。政府整期銀行款只計一次，代墊回收不重複列為收入。'} 歷史人工核銷案件 {data.excluded_cases.length} 案不計入金額；另有 {data.undated_item_count} 筆未定到期日款項未分入月份。</p>
      {basis === 'due' && hasFundingBreakdown && unclassifiedOut > 0n && <p className="finance-scope-note">另有 {financeMoney(unclassifiedOut)} 的待付未分配出款銀行，不列入永豐或台新備款。</p>}
      {basis === 'due' && !!data.undated_items?.length && <details className="case-accounting-card">
        <summary>未排期應付 · 待付 {financeMoney(data.undated_payable_ntd ?? null)}（{data.undated_items.length} 筆）</summary>
        <p>這些款項沒有正式付款日，不計入任何月份或銀行備款小計。</p>
        <div className="finance-table-container"><table className="finance-table" aria-label="未排期應付明細">
          <thead><tr><th>案件／對象</th><th>款項</th><th>預計出款銀行</th><th className="finance-num">待付</th></tr></thead>
          <tbody>{data.undated_items.map(item=><tr key={`${item.case_no}:${item.identity}`}>
            <td><button type="button" className="finance-btn-link" onClick={()=>onCase(item.case_no)}>{item.case_no}</button><small>{item.party}</small></td>
            <td>{item.label}</td><td>{item.payout_account ? payoutName[item.payout_account] : '未分配'}</td><td className="finance-num">{financeMoney(item.remaining_ntd)}</td>
          </tr>)}</tbody>
        </table></div>
      </details>}
      <section className="case-accounting-card" aria-label="按確認月份認列差額"><h3>差額認列 · 依確認處理月份</h3><p>依人員實際確認處理月份列示；與原到期月份及銀行收付月份分開，不重複列為現金收支。</p>{data.recognition_unavailable_reason?<p role="status">部分差額關聯統計範圍外案件，尚缺正式分配金額，無法正確拆分。</p>:data.recognitions?.length?<div className="finance-table-container"><table className="finance-table"><thead><tr><th>確認月份</th><th>處理方式</th><th className="finance-num">認列金額</th></tr></thead><tbody>{Object.values((data.recognitions??[]).reduce<Record<string,{month:string;action:string;amount:bigint}>>((groups,event)=>{const month=event.confirmed_on.slice(0,7);const key=month+':'+event.action;const row=groups[key]??{month,action:event.action,amount:0n};row.amount+=BigInt(event.amount_ntd);groups[key]=row;return groups;},{})).map(row=><tr key={row.month+row.action}><td>{row.month}</td><td>{{loss:'確認收不回，記錄損失',reduce_service_fee:'同意減收服務費',union_bank_fee:'由工會負擔手續費',absorb_overpayment:'工會承擔超付款，不再追回',cancellation_fee_revenue:'取消違約金營收',cancellation_fee_reversal:'取消違約金營收沖正'}[row.action]??row.action}</td><td className="finance-num">{financeMoney(row.action==='cancellation_fee_reversal'?-row.amount:row.amount)}</td></tr>)}</tbody></table></div>:<p>所選月份尚無差額認列。</p>}</section>
    </div>}{onPayableReview && <HistoricalPayableLookup month={range.start_month} revision={revision} onCase={onPayableReview} />}{download && <p role="status">{download}</p>}{showPayablesModal && (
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
              {data?.rows && data.rows.length > 1 && (
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center', marginTop: 10 }}>
                  <span style={{ fontSize: '0.8rem', color: '#74593f' }}>目前查詢月份快速選擇：</span>
                  {data.rows.map(r => (
                    <button
                      key={r.month}
                      type="button"
                      className="finance-btn-secondary"
                      style={{
                        padding: '4px 10px',
                        fontSize: '0.8rem',
                        borderRadius: 6,
                        backgroundColor: payablesTargetMonth === r.month ? '#fff0e8' : undefined,
                        borderColor: payablesTargetMonth === r.month ? '#ab482d' : undefined,
                        fontWeight: payablesTargetMonth === r.month ? 700 : 400
                      }}
                      onClick={() => setPayablesTargetMonth(r.month)}
                    >
                      {r.month}
                    </button>
                  ))}
                </div>
              )}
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
