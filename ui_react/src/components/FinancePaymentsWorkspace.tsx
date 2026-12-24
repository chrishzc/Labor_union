import { useStaffIdentityLabels } from './StaffIdentityProvider';
/** Owner payment status is independent of whether an amount is confirmed. */
import { useEffect, useRef, useState } from 'react';
import { cashRequirementsQueryClient, type CashRequirementRow } from '../api/accounts_payable/cash_requirements_query_client';
import { AccountsPayableExportPreflight } from './AccountsPayableExportPreflight';
import { accountsPayableExportClient } from '../api/accounts_payable/accounts_payable_export_client';
import { financeMoney } from './FinanceReceiptsWorkspace';
import { isViewAccessDenied } from '../pages/admin_operations_view_cache';
import { caseCategoriesClient, type FinanceCaseCategory, type FinanceCaseFilter } from '../api/client_finance/case_categories_client';

const types = { staff_payable: '月嫂薪資', client_refund: '客戶退款', client_subsidy_return: '補助退款' };
const awaitsSubsidyData = (row: CashRequirementRow) => row.pending_reasons.length > 0 || (row.certainty === 'estimated' && row.payment_type === 'client_subsidy_return');
const paymentLabels = { pending: '待付款', partially_paid: '部分付款', paid: '已付款', settled: '已結清' };
type Props = { pendingOnly?: boolean; revision: number; targetMonth: string; onMonthChange: (value: string) => void; onOpenStaff: (staffId?: number) => void; onOpenCase: (caseNo: string) => void; onOpenSubsidy: (caseNo: string) => void; onOpenBank: () => void };
export function FinancePaymentsWorkspace({pendingOnly=false, revision, targetMonth, onMonthChange, onOpenStaff, onOpenCase, onOpenBank }: Props) {
  const staffIdentity = useStaffIdentityLabels();
  const [rows, setRows] = useState<CashRequirementRow[]>([]);
  const [hasData, setHasData] = useState(false);
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [type, setType] = useState('all');
  const [caseCategory,setCaseCategory]=useState<FinanceCaseFilter>('subsidy');
  const [categories,setCategories]=useState(new Map<string,FinanceCaseCategory>());
  const [status, setStatus] = useState('all');
  const [search, setSearch] = useState('');
  const [month, setMonth] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [download, setDownload] = useState('');
  const [downloading, setDownloading] = useState(false);
  const downloadController = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController(); setState('loading');
    queueMicrotask(() => {
      if (controller.signal.aborted) return;
      const categoryRead = caseCategoriesClient.query(controller.signal);
      const publish = (data: CashRequirementRow[], caseCategories: Map<string,FinanceCaseCategory>) => {
        if (controller.signal.aborted) return;
        if(data.some(row=>!caseCategories.has(row.case_no))) throw new Error('case_category_missing');
        setRows(data); setCategories(caseCategories); setHasData(true);
      };
      void Promise.all([
        cashRequirementsQueryClient.queryAll(controller.signal, async page => {
          if (page.length) publish(page, await categoryRead);
        }),
        categoryRead,
      ]).then(([data,caseCategories]) => {
        if (!controller.signal.aborted) { publish(data,caseCategories); setState('ready'); }
      }).catch(error => {
        if (controller.signal.aborted) return;
        if (isViewAccessDenied(error)) { setRows([]); setCategories(new Map()); setHasData(false); }
        setState('error');
      });
    });
    return () => controller.abort();
  }, [revision, refresh]);
  useEffect(() => () => downloadController.current?.abort(), []);
  useEffect(() => { downloadController.current?.abort(); setDownloading(false); setDownload(''); }, [targetMonth]);
  const filtered = rows.filter(row => (!pendingOnly || row.certainty !== 'confirmed' || row.payment_date===null || row.pending_reasons.length > 0) && (caseCategory==='all'||categories.get(row.case_no)===caseCategory) && (type === 'all' || row.payment_type === type)
    && (status === 'all' || (status === 'data_pending' ? awaitsSubsidyData(row) : status === 'confirmed' ? row.certainty === 'confirmed' && row.payment_status === 'pending' && row.pending_reasons.length === 0 : row.payment_status === status))
    && (!month || !row.payment_date || row.payment_date.startsWith(month))
    && `${row.case_no} ${row.payment_type === 'staff_payable' ? staffIdentity.label(row.staff_id, row.recipient_name) : row.recipient_name ?? ''}`.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  const total = (certainty: CashRequirementRow['certainty']) => filtered.filter(row => row.certainty === certainty && (certainty !== 'confirmed' || row.pending_reasons.length === 0)).reduce((sum, row) => sum + (row.unpaid_amount_ntd ?? 0), 0);
  const exportXlsx = async () => {
    downloadController.current?.abort(); const controller = new AbortController(); downloadController.current = controller;
    setDownloading(true); setDownload('');
    try {
      const artifact = await accountsPayableExportClient.download(targetMonth, controller.signal);
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(artifact.blob); const link = document.createElement('a');
      link.href = url; link.download = artifact.filename; document.body.appendChild(link); link.click(); link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000); setDownload(`已送出下載：${artifact.filename}`);
    } catch { if (!controller.signal.aborted) setDownload('下載失敗，請確認登入與付款資料後再試。'); }
    finally { if (!controller.signal.aborted) setDownloading(false); }
  };
  return <section className="finance-workspace finance-collection" aria-label="付款清單">
    <div className="finance-section-heading"><div><h2>付款</h2><p>月嫂薪資、客戶退款與補助退款，一份清單安排付款。</p></div><div className="finance-row-actions"><button type="button" onClick={() => onOpenStaff()}>人員與歷史付款</button><button type="button" onClick={() => setRefresh(value => value + 1)}>重新整理</button></div></div>
    <div className="finance-filter-bar">
      <label>案件類別<select aria-label="案件類別" className="finance-select" value={caseCategory} onChange={event=>setCaseCategory(event.target.value as FinanceCaseFilter)}><option value="subsidy">補助案件</option><option value="non_citizen">非市民案件</option><option value="all">全部案件</option></select></label>
      <label>款項類型<select className="finance-select" value={type} onChange={event => setType(event.target.value)}><option value="all">全部類型</option>{Object.entries(types).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
      <label>付款狀態<select className="finance-select" value={status} onChange={event => setStatus(event.target.value)}><option value="all">全部</option><option value="confirmed">確認待付</option><option value="data_pending">計算資料待確認</option><option value="partially_paid">部分付款</option><option value="paid">已付款</option><option value="settled">已結清</option></select></label>
      <label>付款月份<input className="finance-input" type="month" value={month} onChange={event => setMonth(event.target.value)} /></label>
      <label className="finance-search">搜尋<input className="finance-input" value={search} maxLength={100} placeholder="受款人或案件編號" onChange={event => setSearch(event.target.value)} /></label>
      {month && <button type="button" className="finance-reload-btn" onClick={() => setMonth('')}>全部月份</button>}
    </div>
    {state === 'loading' && !hasData && <p className="finance-state" role="status">正在查詢付款資料…</p>}
    {state === 'error' && <p className="finance-state error" role="alert">付款資料暫時無法取得，請重新整理。</p>}
    {hasData && <>
      <div className="finance-inline-summary" aria-label="付款摘要"><span>{filtered.length} 筆</span>{state !== 'ready' && <span>目前已載入資料小計（尚未完整）</span>}<span>確認待付 <strong>{financeMoney(total('confirmed'))}</strong></span><span>預估 <strong>{financeMoney(total('estimated'))}</strong></span>{filtered.some(row => row.unpaid_amount_ntd === null) && <span>部分金額待確認，未計入合計</span>}</div>
      <div className="finance-table-container"><table className="finance-table"><thead><tr><th>受款人／案件</th><th>款項類型</th><th className="finance-num">待付金額</th><th>付款日期</th><th>狀態</th><th>操作</th></tr></thead><tbody>{filtered.map(row => <tr key={row.row_id}>
        <td><strong>{row.payment_type === 'staff_payable' ? staffIdentity.label(row.staff_id, row.recipient_name) : row.recipient_name ?? '待確認受款人'}</strong><small className="finance-secondary">{row.case_no}</small></td><td>{types[row.payment_type]}</td><td className="finance-num">{financeMoney(row.unpaid_amount_ntd)}</td><td>{row.payment_date ?? '待確認'}{row.date_is_estimate && <small className="finance-secondary">預估日期</small>}</td>
        <td><span className={`finance-badge ${row.payment_status === 'paid' || row.payment_status === 'settled' ? 'finance-badge-paid' : row.certainty === 'estimated' ? 'finance-badge-stage' : 'finance-badge-unpaid'}`}>{row.payment_status !== 'pending' ? paymentLabels[row.payment_status] : row.source === 'missing_payroll' ? '服務與薪資資料待確認' : row.pending_reasons.length > 0 ? '待確認' : row.certainty === 'confirmed' ? '確認待付' : awaitsSubsidyData(row) ? '計算資料待確認' : '待確認'}</span>{row.pending_reasons.length > 0 && <small className="finance-secondary">{row.pending_reasons.join('；')}</small>}</td>
        <td className="finance-row-actions">{row.payment_type === 'client_subsidy_return' ? <button type="button" onClick={() => onOpenCase(row.case_no)}>查看案件</button> : row.payment_type === 'staff_payable' ? row.staff_id ? <button type="button" onClick={() => onOpenStaff(row.staff_id!)}>人員付款明細</button> : <button type="button" onClick={() => onOpenStaff()}>選擇人員明細</button> : <button type="button" onClick={() => onOpenCase(row.case_no)}>案件付款紀錄</button>}</td>
      </tr>)}</tbody></table></div>
      {state === 'ready' && !filtered.length && <p className="finance-state">沒有符合條件的付款項目。</p>}
      {state !== 'ready' && <div className="finance-row-actions"><p role="status">已載入 {rows.length} 筆；{state === 'loading' ? '總數確認中' : '讀取中斷，已保留資料'}</p>{state === 'error' && <button type="button" className="finance-btn-secondary" onClick={() => setRefresh(value => value + 1)}>重試載入其餘資料</button>}</div>}
      {month && <p className="subsidy-refund-note">付款日期尚未確認的項目仍列出，供後續核對。</p>}
    </>}
    <div className="finance-export-bar"><label>會計清冊月份<input type="month" className="finance-input" value={targetMonth} onChange={event => { if (event.target.value) onMonthChange(event.target.value); }} /></label><button type="button" className="finance-btn-primary" data-control-id="finance.accounts-payable.export-xlsx" disabled={downloading} onClick={() => void exportXlsx()}>{downloading ? '正在準備下載…' : '下載應付帳款 Excel'}</button><p>依既有付款條件匯出正式清冊；預估、待確認款項及畫面篩選不會改變匯出條件。</p></div>
    <AccountsPayableExportPreflight month={targetMonth} revision={revision} onOpenCase={onOpenCase}
      onChanged={() => setRefresh(value => value + 1)} />
    {download && <p role="status">{download}</p>}
    <div className="finance-footer-note">已付與沖正紀錄可在案件、人員明細查閱。<button type="button" onClick={onOpenBank}>前往銀行對帳</button></div>
  </section>;
}
