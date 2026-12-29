import { useEffect, useRef, useState } from 'react';

import { accountsPayableQueryClient } from '../api/accounts_payable/accounts_payable_query_client';
import type { AccountsPayablePreview, UnselectedSubsidyCase } from '../api/accounts_payable/accounts_payable_query_schemas';
import { monthlyAccountingClient } from '../api/finance_import/monthly_accounting_client';
import { financeAccountingClient, type CaseSubsidyPlan } from '../api/finance_import/finance_accounting_client';
import { useAdminOperationsViews } from '../pages/admin_operations_view_cache';
import { formatAccountingQueryError } from './case_accounting_presentation';
import { FinanceSubsidyPlanForm } from './FinanceSubsidyPlanForm';
import { financeMoney } from './FinanceReceiptsWorkspace';
import './AccountsPayableExportPreflight.css';

type Props = {
  month: string;
  revision?: number;
  onOpenCase: (caseNo: string) => void;
  onChanged?: () => void;
};

export function AccountsPayableExportPreflight({ month, revision, onOpenCase, onChanged }: Props) {
  const views = useAdminOperationsViews();
  const [state, setState] = useState<{month: string; result: AccountsPayablePreview | null; error?: string}>();
  const [retry, setRetry] = useState(0);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [blocked, setBlocked] = useState<string[]>([]);
  const [editing, setEditing] = useState<{item: UnselectedSubsidyCase; plan: CaseSubsidyPlan}>();
  const [highlight, setHighlight] = useState<{ month: string; caseNo: string }>();
  const refreshPending = useRef(false);
  const pendingRead = useRef<AbortController | undefined>(undefined);

  useEffect(() => {
    if (!month) return;
    const controller = new AbortController();
    void accountsPayableQueryClient.query(month, { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) setState({ month, result });
    }).catch(error => {
      if (!controller.signal.aborted) setState({ month, result: null, error: formatAccountingQueryError(error, '無法讀取匯出預檢。') });
    });
    return () => controller.abort();
  }, [month, retry, revision]);
  useEffect(() => {
    setEditing(undefined);
    return () => pendingRead.current?.abort();
  }, [month]);

  function reload() {
    setState(undefined);
    setRetry(value => value + 1);
  }

  function invalidate() {
    views.invalidateFinance();
    onChanged?.();
    reload();
  }

  async function refresh() {
    if (refreshPending.current) return;
    refreshPending.current = true;
    setBusy(true);
    setNotice('');
    try {
      const result = await monthlyAccountingClient.refreshOpenAccounting();
      setBlocked(result.blocked_settlement_cases);
      setNotice(`已更新 ${result.updated_cases} 案、整理 ${result.rebalanced_installments} 筆分期${result.failed_cases ? `；${result.failed_cases} 案未能整理` : ''}。`);
    } catch {
      setNotice('整理結果尚未確認，請先核對更新後的預檢清單。');
    } finally {
      invalidate();
      refreshPending.current = false;
      setBusy(false);
    }
  }

  async function choose(item: UnselectedSubsidyCase) {
    pendingRead.current?.abort();
    const controller = new AbortController();
    pendingRead.current = controller;
    try {
      const plan = await financeAccountingClient.subsidyPlan(item.case_no, controller.signal);
      if (controller.signal.aborted) return;
      if (plan.version !== item.plan_version || plan.events.length > 0) {
        setNotice('補助方案已變更，已重新查詢清冊。');
        reload();
        return;
      }
      setEditing({ item, plan });
    } catch {
      if (!controller.signal.aborted) setNotice('無法讀取目前的補助方案，請重新查詢。');
    }
  }

  if (!month) return null;
  const result = state?.month === month ? state.result : undefined;
  const preflight = result?.preflight;
  const highlighted = highlight?.month === month && result?.rows.some(row => row.case_numbers.includes(highlight.caseNo));
  return <section className="finance-case-subview payable-export-preflight" aria-label="應付帳款匯出預檢">
    <h4>匯出月份預檢</h4>
    {result === undefined && <p role="status">正在查詢匯出清冊…</p>}
    {result === null && <p role="alert">{state?.error ?? '無法讀取匯出預檢。'} <button type="button" onClick={reload}>重新查詢預檢</button></p>}
    {result && preflight && <>
      <div className="payable-export-metrics">
        <span>預計匯出 <strong>{result.row_count} 筆</strong></span>
        <span>預計匯出總額 <strong>{financeMoney(result.total_amount_ntd)}</strong></span>
        <span>待整理 <strong>{preflight.needs_refresh_count} 筆</strong></span>
        <span>未選補助方案 <strong>{preflight.unselected_scheme_cases.length} 案</strong></span>
      </div>
      {preflight.needs_refresh_count > 0 && <p className="subsidy-refund-note">
        {preflight.refresh_breakdown}{' '}
        <button type="button" disabled={busy} onClick={() => void refresh()}>{busy ? '整理中…' : '一鍵整理並重算分期'}</button>
      </p>}
      {preflight.blocked_settlement_cases.map(item => <p key={item.case_no}>
        <button type="button" className="finance-btn-link" onClick={() => onOpenCase(item.case_no)}>{item.case_no}</button> {item.reason}
      </p>)}
      {preflight.unselected_scheme_cases.map(item => <div key={item.case_no} className="case-accounting-card payable-export-plan-card">
        <button type="button" className="finance-btn-link" onClick={() => onOpenCase(item.case_no)}>{item.case_no}</button>
        {' '}{item.client_name} {item.identity_status} {item.staff_names.join('、')}
        <p>案件總額 {financeMoney(item.case_total_ntd)}｜客戶已付 {financeMoney(item.client_paid_ntd)}｜未收差額 {financeMoney(item.client_unpaid_ntd)}｜補助金額 {financeMoney(item.subsidy_ntd)}</p>
        <p>{item.full_subsidy ? '全額免自備' : item.client_unpaid_ntd === item.subsidy_ntd ? '未收差額＝補助金額' : item.client_unpaid_ntd === 0 ? '客戶已全額付清' : '請依正式收款核對補助方案'}</p>
        {editing?.item.case_no === item.case_no
          ? <FinanceSubsidyPlanForm key={item.case_no} caseNo={item.case_no} source={editing.plan} exportPreflight
              fullSubsidy={item.full_subsidy} subsidyAmount={item.subsidy_ntd}
              onBack={() => setEditing(undefined)} onSaved={() => {
                setEditing(undefined);
                setHighlight({ month, caseNo: item.case_no });
                invalidate();
              }} />
          : <button type="button" disabled={busy || !!editing} onClick={() => void choose(item)}>補選補助方案</button>}
      </div>)}
    </>}
    {highlighted && <p role="status"><mark>{highlight?.caseNo} 已納入本月匯出清冊。</mark></p>}
    {notice && <p role="status">{notice}</p>}
    {blocked.filter(caseNo => !preflight?.blocked_settlement_cases.some(item => item.case_no === caseNo)).map(caseNo =>
      <p key={caseNo}><button type="button" className="finance-btn-link" onClick={() => onOpenCase(caseNo)}>{caseNo}</button> 請先核對退款、分期或追償。</p>)}
  </section>;
}
