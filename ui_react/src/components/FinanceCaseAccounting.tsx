import { FeedbackBanner } from './ui/FeedbackBanner';
import { fundingPortionPresentation } from './funding_portion_presentation';
import { useStaffIdentityLabels } from './StaffIdentityProvider';
import {differenceResolutionClient,type StaffRecoveryView} from '../api/client_finance/difference_resolution_client';
import {StaffOverpaymentRecoveryActions} from './StaffOverpaymentRecoveryActions';
/**
 * File: FinanceCaseAccounting.tsx
 * Description: 案件帳務精簡抽屜與警示清單，提供各期核銷、補助方案、銀行對帳虛擬帳號與退款帳戶核對。
 */
import { CancellationSettlementAccounting } from './CancellationSettlementAccounting';
import { OrderCancellationPanel } from './OrderCancellationPanel';
import { OrderTermsMutationPanel } from './OrderTermsMutationPanel';
import { AccountingDifferencePanel } from './AccountingDifferencePanel';
import { financeImportQueryClient } from '../api/finance_import/finance_import_query_client';
import { subscribeCaseAccountingChanges } from '../api/shared/case_accounting_changes';
import { useAdminOperationsViews } from '../pages/admin_operations_view_cache';
import { ClientRefundReturnReconciliationPanel } from './ClientRefundReturnReconciliationPanel';
import {useCallback,useEffect,useLayoutEffect,useMemo,useRef,useState} from 'react';
import {financeAccountingClient,type CaseAccounting,type AccountingWarning} from '../api/finance_import/finance_accounting_client';
import {monthlyAccountingClient,type HistoricalAccountingMarker} from '../api/finance_import/monthly_accounting_client';
import {sessionClient} from '../api/auth/session_client';
import {ordersQueryClient} from '../api/orders/order_query_client';
import type {OrderDetail} from '../api/orders/order_query_schemas';
import {clientRegistryClient} from '../api/client_registry/client_registry_client';
import type {ClientRegistryDetail} from '../api/client_registry/client_registry_schemas';
import {caseVirtualAccountClient,type CaseVirtualAccountView} from '../api/client_finance/case_virtual_account_client';
import { collectionStageLabels, financeMoney as money } from '../shared/finance_presentation';
import {useUnsavedChanges,useUnsavedNavigation} from './UnsavedChanges';
import {ApiHttpError} from '../api/shared/typed_errors';
import {FinanceSubsidyPlanForm,FinanceCaseBankMemos,subsidyPlanLabels,subsidyPlanTargets} from './FinanceSubsidyPlanForm';
import {CaseManualSupplementWorkbench} from './CaseManualSupplementWorkbench';
import {ClientFirstDueDateAdjustment} from './ClientFirstDueDateAdjustment';
import {ClientDepositReversal} from './ClientDepositReversal';
import type { FinanceBankTransaction } from '../api/finance_import/finance_import_query_schemas';
import { ClientReceiptReconciliationPanel } from './ClientReceiptReconciliationPanel';
import { StaffPayoutRemediationWorkbench } from './StaffPayoutRemediationWorkbench';
import { FinanceImportCorrectionForm } from './FinanceImportCorrectionForm';
import { BankTransactionFacts } from './FinanceBankReconciliationWorkspace';
import { bankReconciliationUnavailableReason, financeImportReviewReason, isTaishinStaffSubsidy } from '../adapters/finance/finance_import_query_adapter';
import { AccountingParametersCard } from './AccountingParametersCard';
import { UnsettledAccountingAdjustment, type AdjustmentStatus } from './UnsettledAccountingAdjustment';
import { AccountingParametersDrawer } from './AccountingParametersDrawer';
import { accountingPricingClient, casePricingReadError, type CasePricing } from '../api/client_finance/accounting_pricing_client';
import {formatAccountingQueryError,formatAccountingReasonForUser,isStaffSettlementReason,isChineseUserMessage,fullSubsidyPlanLabels,fullSubsidyDirectTarget,isDirectSubsidyArrangement,noSubsidyRequired,unallocatedPaymentLabel} from './case_accounting_presentation';
import './FinanceCaseAccounting.css';
import { OrderAttributionFundingReview } from './OrderAttributionFundingReview';
import './FinanceCompactCase.css';

function SubsidyPayablesPending({caseNo, version, scheme}: {caseNo: string; version: number; scheme: 'advance' | 'split'}) {
 const [reason, setReason] = useState('正在檢查未建立原因。');
 useEffect(() => {
  const controller = new AbortController();
  setReason('正在檢查未建立原因。');
  void financeAccountingClient.previewSubsidyPlan(caseNo, {
   scheme, expected_version: version,
  }, controller.signal).then(preview => {
   if (controller.signal.aborted) return;
   setReason(preview.manual_adjustment_reminder ||
    (preview.blocker ? formatAccountingReasonForUser(preview.blocker,
       isChineseUserMessage(preview.blocker) ? preview.blocker : undefined)
     : preview.confirmation_only ? (scheme === 'split'
       ? '服務尚未結束，完工後才會建立正式補助分期；目前僅保留方案設定。'
       : '服務尚未正式結束。')
     : preview.payables.length ? (scheme === 'split'
       ? '已符合建立正式補助分期條件，可於上方「02 補助方案」重新確認以補建分期。'
       : '已符合條件，可到補助方案重新確認並補建退款。')
     : scheme === 'split' ? '請確認本案補助金額及現有月嫂應付明細。'
     : '請確認本案補助金額及現有退款明細。'));
  }).catch(error => {
   if (!controller.signal.aborted) setReason(formatAccountingQueryError(error,'暫時無法取得未建立原因，請重新讀取案件。'));
  });
  return () => controller.abort();
 }, [caseNo, version, scheme]);
 return <p role="status">{scheme === 'advance' && '已確認先墊後退，正式補助退款尚未建立。'}{reason}</p>;
}

function SubsidyEstimateCard({amountNtd, estimate}: {
 amountNtd: number | bigint | null;
 estimate: NonNullable<CaseAccounting['subsidy_payments']>[number] | undefined;
}) {
 const staffIdentity = useStaffIdentityLabels();
 if (amountNtd === null) return null;
 return <div className="finance-subsidy-summary-card">
   <strong>預估補助給付 {money(amountNtd)}
    {estimate && <> · {(estimate.recipient === 'staff' && estimate.staff_id != null ? staffIdentity.label(estimate.staff_id, estimate.party, estimate.staff_union_no) : estimate.party) || '收款對象待確認'} · {estimate.due_date ?? '日期待確認'}</>}
   </strong>
 </div>;
}

function orderStatusBadgeClass(status: string): string {
  if (status === '服務中' || status === '歷史訂單－服務中') return 'finance-order-status-badge is-in-service';
  if (status === '訂單完成' || status === '歷史訂單－服務完成' || status === '歷史訂單－帳務完成') {
    return 'finance-order-status-badge is-completed';
  }
  if (status === '訂單取消') return 'finance-order-status-badge is-cancelled';
  return 'finance-order-status-badge is-unserved';
}

const TAIWAN_BANKS: Record<string, string> = {
  '004': '臺灣銀行', '005': '土地銀行', '006': '合作金庫', '007': '第一銀行', '008': '華南銀行', '009': '彰化銀行',
  '011': '上海商銀', '012': '台北富邦', '013': '國泰世華', '016': '高雄銀行', '017': '兆豐銀行', '050': '臺灣企銀',
  '052': '渣打銀行', '053': '台中銀行', '054': '京城銀行', '102': '華泰銀行', '103': '新光銀行', '108': '陽信銀行',
  '147': '三信商銀', '700': '中華郵政', '803': '聯邦銀行', '805': '遠東銀行', '806': '元大銀行', '807': '永豐銀行',
  '808': '玉山銀行', '809': '凱基銀行', '810': '星展銀行', '812': '台新銀行', '816': '安泰銀行', '822': '中國信託',
};

export function formatBankDisplay(code: string | null | undefined): string {
  if (!code) return '';
  const trimmed = code.trim();
  if (trimmed.length < 3) return trimmed;
  const head = trimmed.slice(0, 3);
  const branch = trimmed.length > 3 ? trimmed.slice(3) : '';
  const bankName = TAIWAN_BANKS[head];
  if (!bankName) return branch ? `${head}（分行 ${branch}）` : head;
  return branch ? `${head} ${bankName}（分行 ${branch}）` : `${head} ${bankName}`;
}

const labels={over_received:'客戶超收',over_paid:'付款超付',under_paid:'付款差額超過 100 元'};
type Stage = keyof typeof collectionStageLabels;
const stages:Stage[]=['deposit','first','second'];
function receiptSource(bank:string|null):string {
 return bank==='manual'?'人工補登':bank==='sinopac'?'永豐':bank==='taishin'?'台新':bank==='legacy'?'歷史匯入':'原來源';
}

export function AccountingWarningList({ data, onChange }: { data: CaseAccounting; onChange: (data: CaseAccounting) => void }) {
  const staffIdentity = useStaffIdentityLabels();
  const [showDismissed, setShowDismissed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useUnsavedChanges('帳務警示解除', [], { busy });
  async function dismiss(row: AccountingWarning) {
    setBusy(true); setError('');
    try { onChange(await financeAccountingClient.dismiss(data.case_no, row)); }
    catch { setError('解除失敗或款項已變更，請重新整理後確認。'); }
    finally { setBusy(false); }
  }
  return <section className="case-accounting-card" aria-label="共用帳務警示">
    <div className="finance-section-heading"><h3>帳務警示 · 待檢查 {data.pending_warning_count}</h3><label><input type="checkbox" checked={showDismissed} onChange={event => setShowDismissed(event.target.checked)} /> 顯示已解除</label></div>
    {error && <p role="alert">{error}</p>}
    {data.warnings.filter(row => showDismissed || !row.dismissed).map(row => <div className="case-accounting-warning" key={`${row.item_identity}:${row.kind}:${row.difference_ntd}`}>
      <div><strong>{labels[row.kind]}</strong><p>{[...data.client_items, ...data.staff_items].find(item => item.identity === row.item_identity)?.label} · {(() => {
        const staffItem = data.staff_items.find(item => item.identity === row.item_identity);
        return staffItem ? staffIdentity.label(staffItem.staff_id, staffItem.party, staffItem.staff_union_no)
          : data.client_items.find(item => item.identity === row.item_identity)?.party;
      })()} · 應收／應付 {money(row.expected_ntd)}，實收／實付 {money(row.actual_ntd)}；差額 {money(row.difference_ntd)}</p></div>
      {row.dismissed ? <span>已解除 · {row.dismissed_by} · {row.dismissed_at}</span> : <button className="finance-btn-secondary" disabled={busy} type="button" onClick={() => void dismiss(row)}>解除警示</button>}
    </div>)}
    {!data.warnings.some(row => showDismissed || !row.dismissed) && <p className="finance-state">目前沒有{showDismissed ? '' : '待檢查'}帳務警示。</p>}
  </section>;
}

function CaseRefundReconciliation({
  row,
  data,
  obligations,
  selectedIds,
  onSelectionChange,
  initialKind,
  onPosted,
  reportBusy,
  selectionBusy,
  onViewCase,
  previewOnMount,
}: {
  row: FinanceBankTransaction;
  data: CaseAccounting;
  obligations: CaseAccounting['client_items'];
  selectedIds: string[];
  onSelectionChange: (updater: (prev: string[]) => string[]) => void;
  initialKind: 'client_subsidy_return' | 'client_refund';
  onPosted: () => void;
  reportBusy: (busy: boolean) => void;
  selectionBusy: boolean;
  onViewCase?: () => void;
  previewOnMount?: boolean;
}) {
  const [showReassign, setShowReassign] = useState(false);
  const bankTotal = row.amount_ntd;
  const dueTotal = obligations.filter(item => selectedIds.includes(item.identity)).reduce((sum, item) => sum + Number(item.remaining_ntd ?? 0), 0);
  const diff = bankTotal - dueTotal;

  return (
    <div className="case-accounting-card finance-advanced-reconciliation-card" aria-label="客戶退款核銷">
      <div className="finance-section-heading">
        <div className="finance-reconciliation-heading-group">
          <h3>待沖銷銀行退款與案件待退款對核</h3>
          <span className="finance-tag-imported">客戶退款沖銷</span>
        </div>
      </div>

      <div className="finance-advanced-reconciliation-guide">
        <strong>💡 作用說明：</strong>銀行對帳單已辨識到本案的退款流水（如下左側）。請確認要將此筆款項<strong>沖抵哪一項待退款項</strong>（如下右側）。核對確認後，系統將正式記錄實退並更新退款狀態。
      </div>

      <div className="finance-recon-deck">
        <div className="finance-recon-deck-grid">
          {/* 左側：銀行退款出款 */}
          <div className="finance-recon-col finance-recon-col-bank">
            <div className="finance-recon-col-header">
              <span className="finance-recon-badge-step">步驟 1</span>
              <h4>銀行已退款項（來源流水）</h4>
            </div>
            <div className="finance-table-container">
              <table className="finance-table finance-recon-table">
                <thead>
                  <tr>
                    <th>納入</th>
                    <th>退款日期</th>
                    <th>銀行來源</th>
                    <th>退款金額</th>
                  </tr>
                </thead>
                <tbody>
                  <tr className="is-selected-row">
                    <td>
                      <input type="checkbox" checked disabled readOnly aria-label={`納入銀行退款 ${row.row_id}`} />
                    </td>
                    <td><strong>{row.transaction_date ?? '日期未提供'}</strong></td>
                    <td>
                      <span>{row.bank === 'sinopac' ? '永豐銀行' : row.bank === 'taishin' ? '台新銀行' : '銀行出款'}</span>
                      <small className="finance-mono-sub">{row.reference}</small>
                    </td>
                    <td><strong className="finance-paid">{money(row.amount_ntd)}</strong></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div className="finance-recon-col-summary">
              <span>已勾選退款合計：<strong>{money(row.amount_ntd)}</strong>（共 1 筆）</span>
            </div>
          </div>

          {/* 中間箭頭 */}
          <div className="finance-recon-arrow-divider" aria-hidden="true">
            <span className="finance-recon-arrow-icon">➔</span>
            <small>沖抵核銷</small>
          </div>

          {/* 右側：案件待退款項 */}
          <div className="finance-recon-col finance-recon-col-target">
            <div className="finance-recon-col-header">
              <span className="finance-recon-badge-step">步驟 2</span>
              <h4>預計沖抵待退款項（核銷目標）</h4>
            </div>
            {!obligations.length ? (
              <div className="finance-reconciliation-empty-box">
                <h5 className="finance-empty-title">本案目前沒有可選待退款項</h5>
              </div>
            ) : (
              <div className="finance-recon-obligations-list">
                {obligations.map((item) => {
                  const isChecked = selectedIds.includes(item.identity);
                  return (
                    <label
                      key={item.identity}
                      className={`finance-recon-obligation-item ${isChecked ? 'is-selected-item' : ''}`}
                      style={{ cursor: 'pointer' }}
                    >
                      <input
                        type="checkbox"
                        aria-label={`核銷款項 ${item.identity}`}
                        checked={isChecked}
                        disabled={selectionBusy}
                        onChange={() => onSelectionChange((ids) => ids.includes(item.identity) ? ids.filter((id) => id !== item.identity) : [...ids, item.identity])}
                      />
                      <div className="finance-recon-ob-info">
                        <div className="finance-recon-ob-name">
                          <strong>{item.label || '應退款項'}</strong>
                          <small>{item.due_date ? `到期日：${item.due_date}` : '未提供到期日'}</small>
                        </div>
                        <div className="finance-recon-ob-meta">
                          <span>待退 <strong>{money(item.remaining_ntd)}</strong></span>
                        </div>
                      </div>
                    </label>
                  );
                })}
              </div>
            )}
            <div className="finance-recon-col-summary">
              <span>已勾選待退款：<strong>{money(dueTotal)}</strong>（共 {selectedIds.length} 項）</span>
            </div>
          </div>
        </div>

        {/* 試算與決策條 */}
        <div className="finance-recon-calculation-bar">
          <div className="finance-recon-calc-metrics">
            <div>
              <small>勾選銀行實退</small>
              <strong>{money(bankTotal)}</strong>
            </div>
            <span className="finance-recon-calc-operator">−</span>
            <div>
              <small>對應待退款項</small>
              <strong>{money(dueTotal)}</strong>
            </div>
            <span className="finance-recon-calc-operator">=</span>
            <div>
              <small>沖銷差額</small>
              <strong className={!selectedIds.length ? undefined : diff === 0 ? 'finance-paid' : diff < 0 ? 'finance-diff-under' : 'finance-diff-over'}>
                {!obligations.length || !selectedIds.length ? '尚未核對' : diff === 0 ? '金額相符' : diff < 0 ? `短少 ${money(-diff)}` : `超出 ${money(diff)}`}
              </strong>
            </div>
          </div>

          {obligations.length > 0 && (
            <div className="finance-recon-calc-explanation">
              {!selectedIds.length ? (
                <span>請先選擇本次要核銷的退款款項，再核對金額。</span>
              ) : diff === 0 ? (
                <span>退款金額與本次選取款項相符；請在下方檢查核銷影響並確認核銷。</span>
              ) : (
                <span>退款金額與選取款項存在差額，請在下方核銷表單選擇差額處理方式。</span>
              )}
            </div>
          )}
        </div>

        {/* 無款項時提供合規處置指引面板 */}
        {!obligations.length && (
          <div className="finance-recon-action-guidance">
            <h5>異常處置與業務指引</h5>
            <ul className="finance-recon-guidance-list">
              <li>{initialKind === 'client_subsidy_return'
                ? '本案沒有正式待退的客戶補助款項，請至案件帳務確認補助方案及退款明細。'
                : '本案沒有可用待退款項，請至案件帳務核對退款明細或確認款項歸屬。'}</li>
            </ul>
            <div className="finance-empty-action-group">
              {onViewCase && (
                <button type="button" className="finance-btn-action-primary" onClick={onViewCase} disabled={selectionBusy}>
                  查看本案帳務
                </button>
              )}
              {initialKind !== 'client_subsidy_return' && <button type="button" className="finance-btn-action-secondary" onClick={() => setShowReassign((prev) => !prev)} disabled={selectionBusy}>
                {showReassign ? '收合更正表單' : '更正款項用途／重新歸屬'}
              </button>}
            </div>
            {showReassign && (
              <div style={{ marginTop: '16px', paddingTop: '16px', borderTop: '1px solid #ebdcd1' }}>
                <FinanceImportCorrectionForm
                  rowIdentity={row.row_identity}
                  sourceLabel={row.reference}
                  bankAmount={row.amount_ntd}
                  initialKind={initialKind}
                  initialCaseNo={data.case_no}
                  staff={[]}
                  onPosted={onPosted}
                  onBusyChange={reportBusy}
                />
              </div>
            )}
          </div>
        )}

        {/* 預覽與確認核銷（當有選取款項時） */}
        {selectedIds.length > 0 && (
          <div className="finance-scope-note finance-recon-preview-box">
            <div className="finance-recon-preview-header">
              <h5>核銷處置與預覽確認</h5>
            </div>
            <FinanceImportCorrectionForm
              key={selectedIds.join('|')}
              rowIdentity={row.row_identity}
              sourceLabel={row.reference}
              staff={[]}
              initialKind={initialKind}
              initialCaseNo={data.case_no}
              lockedObligations={obligations.filter((item) => selectedIds.includes(item.identity)).map((item) => ({
                id: item.identity,
                label: `${item.label || '應退款項'} · 待退 ${money(item.remaining_ntd)}`,
              }))}
              previewOnMount={previewOnMount}
              onPosted={onPosted}
              onBusyChange={reportBusy}
            />
          </div>
        )}
      </div>
    </div>
  );
}

function CaseBankReconciliation({ row, data, onPosted, onBusyChange, onViewCase, externalPurposeReview, previewRefundOnMount, onCancellationObserved, refundAccountNo, refundName, subsidySchemeConfirmed }: {
  row: FinanceBankTransaction;
  data: CaseAccounting;
  subsidySchemeConfirmed: boolean;
  onPosted: () => void;
  onBusyChange: (busy: boolean) => void;
  onViewCase?: () => void;
  externalPurposeReview?: boolean;
  previewRefundOnMount?: boolean;
  onCancellationObserved: () => void;
  refundAccountNo: string | null;
  refundName: string;
}) {
  const staffIdentity = useStaffIdentityLabels();
  const target = row.reconciliation_target;
  const [chosenIds, setChosenIds] = useState<string[]>([]);
  const [selectionBusy, setSelectionBusy] = useState(false);
  const [showRefundCorrection, setShowRefundCorrection] = useState(false);
  const [showCancellation, setShowCancellation] = useState(false);
  const [showPurposeConversion, setShowPurposeConversion] = useState(false);
  const [selectedPurposeCandidate, setSelectedPurposeCandidate] = useState<NonNullable<FinanceBankTransaction['pairing_candidates']>[number] | null>(null);
  const [purposeBusy, setPurposeBusy] = useState(false);
  const [purposeError, setPurposeError] = useState('');
  const { requestLeave } = useUnsavedNavigation();
  const requiresSelection = target?.requires_selection ?? false;
  const selectedIds = requiresSelection ? chosenIds : target?.obligation_identities ?? [];
  const staffTarget = useMemo(() => target?.staff_id && selectedIds.length ? {
    staffId: target.staff_id, obligationIdentity: selectedIds[0],
    obligationIdentities: selectedIds,
  } : null, [target, selectedIds]);
  const reportBusy = useCallback((busy: boolean) => {
    setSelectionBusy(busy);
    onBusyChange(busy);
  }, [onBusyChange]);
  const isReceipt = row.classification_type === 'client_receipt';
  const isRefundReturn = row.classification_type === 'client_refund_return';
  const isSubsidyReturn = row.classification_type === 'client_subsidy_return';
  const isStaff = ['staff_payout', 'staff_salary', 'staff_legacy_subsidy'].includes(row.classification_type);
  if (isReceipt && row.status === 'pending' && row.disposition !== 'blocked' && row.service_end_receipt_case_no === data.case_no) {
    return <section className="finance-case-subview" aria-label="案件銀行交易核對">
      <header>
        <h3>客戶繳款 · 核對交易</h3>
      </header>
      <FinanceImportCorrectionForm
        key={`service-end:${row.row_identity}`}
        rowIdentity={row.row_identity}
        sourceLabel="永豐對帳單已驗證同案入款"
        staff={[]}
        initialCaseNo={data.case_no}
        serviceEndCaseNo={data.case_no}
        lockedObligations={[]}
        onPosted={onPosted}
        onBusyChange={reportBusy}
      />
    </section>;
  }
  if (isSubsidyReturn && isDirectSubsidyArrangement(data)) {
    return <section className="bank-fact-card" aria-label="未能核對原因">
      <p>{data.full_subsidy ? '本案已確認政府直撥月嫂，工會無補助款可核銷。' : '本案已確認政府直接退給客戶，工會無補助退款可核銷。'}</p>
      {onViewCase && <button type="button" className="finance-btn-secondary" onClick={() => requestLeave(onViewCase)}>查看本案帳務</button>}
    </section>;
  }
  if (!target || target.case_no !== data.case_no || row.disposition === 'blocked' || (isStaff !== (target.staff_id !== null))
    || (isTaishinStaffSubsidy(row) && row.staff_subsidy_manual_review_allowed !== true)) {
    return <section className="bank-fact-card" aria-label="未能核對原因">
      <p>{financeImportReviewReason(row)}</p>
      <p>{bankReconciliationUnavailableReason(row)}</p>
      {onViewCase && <button type="button" className="finance-btn-secondary" onClick={() => requestLeave(onViewCase)}>查看本案帳務</button>}
    </section>;
  }
  if (isSubsidyReturn && target.obligation_identities.length === 0) {
    return <section className="bank-fact-card" aria-label="未能核對原因">
      <h4>未能核對原因</h4>
      <p>{financeImportReviewReason(row)}</p>
      <p>{data.subsidy_ntd == null
        ? '本案正式補助金額來源待確認，請查看案件帳務中的補助資料。'
        : `本案正式補助金額 ${money(data.subsidy_ntd)}，目前沒有可供核對的正式客戶補助退款款項。`}</p>
      {onViewCase && <button type="button" className="finance-btn-secondary" onClick={() => requestLeave(onViewCase)}>查看本案帳務</button>}
    </section>;
  }
  const canOpenCancellation = (row.bank === 'sinopac' || row.bank === 'taishin') && row.direction === 'outgoing'
    && row.status === 'pending' && row.disposition !== 'blocked'
    && (isStaff || row.classification_type === 'client_refund');
  const canCorrectToRefund = isStaff && row.bank === 'sinopac' && row.direction === 'outgoing'
    && row.status === 'pending';
  const purposeCandidates = row.purpose_review?.candidates ?? [];
  const canConvertPurpose = !externalPurposeReview && !isSubsidyReturn && (row.bank === 'sinopac' || row.bank === 'taishin') && row.direction === 'outgoing'
    && row.status === 'pending' && purposeCandidates.length > 0;
  const items = isStaff ? data.staff_items : data.client_items;
  const direction = isReceipt ? 'receivable' : 'payable';
  const obligations = items.filter(item => item.direction === direction && target.obligation_identities.includes(item.identity));
  if (obligations.length !== target.obligation_identities.length) {
    return <section className="bank-fact-card" aria-label="未能核對原因">
      <p role="alert">原交易的候選已與目前案件款項不一致，請查看本案帳務後重新核對。</p>
      {onViewCase && <button type="button" className="finance-btn-secondary" onClick={() => requestLeave(onViewCase)}>查看本案帳務</button>}
    </section>;
  }
  const initialKind = isSubsidyReturn ? 'client_subsidy_return' : 'client_refund';
  return <section className="finance-case-subview" aria-label="案件銀行交易核對">
    <header>
      <h3>{isRefundReturn ? '客戶退匯' : isReceipt ? '客戶繳款' : isStaff ? (row.bank === 'taishin' ? '補助轉交月嫂' : '月嫂薪資') : '客戶退款'} · 核對交易</h3>
      {isRefundReturn && <p>名冊退款戶名：{refundName || '待確認'} · 名冊退款帳號：{refundAccountNo || '待補齊'}</p>}
    </header>
    {isSubsidyReturn && data.subsidy_ntd === null && <p>本案正式補助金額來源待確認，請查看案件帳務中的補助資料。</p>}
    {isSubsidyReturn && !!obligations.length && onViewCase && <button type="button" className="finance-btn-secondary"
      disabled={selectionBusy} onClick={() => requestLeave(onViewCase)}>查看本案帳務</button>}
    {showCancellation ? <>
      <div className="finance-subview-actions">
        <button type="button" className="finance-btn-secondary" disabled={selectionBusy}
          onClick={() => requestLeave(() => setShowCancellation(false))}>返回核對交易</button>
        <button type="button" className="finance-btn-secondary" disabled={selectionBusy}
          onClick={() => requestLeave(() => { setShowCancellation(false); onViewCase?.(); })}>查看本案帳務</button>
      </div>
      <OrderCancellationPanel caseNo={data.case_no} inBankReconciliation
        onBusyChange={reportBusy} onObserved={onCancellationObserved} />
    </> : <>
    {((canConvertPurpose && !showCancellation && !showRefundCorrection)
      || (canCorrectToRefund && !showPurposeConversion)
      || (canOpenCancellation && !showRefundCorrection && !showPurposeConversion)) && (
      <div className="finance-subview-actions">
        {canConvertPurpose && !showCancellation && !showRefundCorrection && (
          <button
            type="button"
            className="finance-btn-secondary"
            disabled={selectionBusy || purposeBusy}
            onClick={() => {
              setShowPurposeConversion(open => !open);
              if (!selectedPurposeCandidate && purposeCandidates.length > 0) {
                setSelectedPurposeCandidate(purposeCandidates[0]);
              }
            }}
          >
            {showPurposeConversion ? '返回核對交易' : '更正出款用途'}
          </button>
        )}
        {canCorrectToRefund && !showPurposeConversion && <button type="button" className="finance-btn-secondary" disabled={selectionBusy || purposeBusy}
          onClick={() => setShowRefundCorrection(open => !open)}>
          {showRefundCorrection ? '返回月嫂薪資核對' : '改核對客戶退款'}
        </button>}
        {canOpenCancellation && !showRefundCorrection && !showPurposeConversion && <button type="button" className="finance-btn-secondary"
          disabled={selectionBusy || purposeBusy} onClick={() => requestLeave(() => setShowCancellation(true))}>
          {row.classification_type === 'client_refund' ? '取消結算（調整服務天數產生退款）' : '取消結算'}
        </button>}
      </div>
    )}
    {showPurposeConversion && (
      <section className="bank-fact-card" aria-label="更正出款用途" style={{ marginTop: '12px', marginBottom: '12px', padding: '16px', border: '1px solid #ebdcd1', borderRadius: '8px' }}>
        <h4>更正出款用途</h4>
        <p style={{ margin: '0 0 10px 0' }}>請核對原銀行流水（{row.bank === 'sinopac' ? '永豐' : '台新'} · {money(row.amount_ntd)}），選擇本筆出款的用途及對象：</p>
        <fieldset disabled={purposeBusy} style={{ border: 0, padding: 0, margin: '10px 0', display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {purposeCandidates.map(candidate => {
            const key = `${candidate.case_no}:${candidate.purpose}:${candidate.person_id}`;
            const isSelected = selectedPurposeCandidate?.case_no === candidate.case_no
              && selectedPurposeCandidate?.purpose === candidate.purpose
              && selectedPurposeCandidate?.person_id === candidate.person_id;
            return (
              <label key={key} style={{ display: 'flex', alignItems: 'center', gap: '8px', cursor: 'pointer' }}>
                <input
                  type="radio"
                  name="case-subview-purpose-candidate"
                  checked={isSelected}
                  onChange={() => setSelectedPurposeCandidate(candidate)}
                />
                <span>
                  {candidate.case_no} · {candidate.purpose === 'client_refund' ? '客戶退款' : candidate.purpose === 'staff_salary' ? '月嫂薪資' : candidate.purpose}
                  {candidate.purpose === 'staff_salary' ? ` · ${staffIdentity.label(candidate.person_id, candidate.person_name)}`
                    : candidate.person_name ? ` · ${candidate.person_name}` : ''}
                </span>
              </label>
            );
          })}
        </fieldset>
        {purposeError && <FeedbackBanner variant="error">{purposeError}</FeedbackBanner>}
        <div style={{ display: 'flex', gap: '8px' }}>
          <button
            type="button"
            className="finance-btn-primary"
            disabled={!selectedPurposeCandidate || purposeBusy}
            onClick={async () => {
              if (!selectedPurposeCandidate) return;
              setPurposeBusy(true);
              reportBusy(true);
              setPurposeError('');
              try {
                const version = row.purpose_review?.classification_version ?? 0;
                await financeImportQueryClient.pairBankTransaction(row.row_id, selectedPurposeCandidate, version);
                setShowPurposeConversion(false);
                onPosted();
              } catch (err) {
                setPurposeError(err instanceof Error ? err.message : '變更出款用途失敗，請稍候重試。');
              } finally {
                setPurposeBusy(false);
                reportBusy(false);
              }
            }}
          >
            {purposeBusy ? '處理中…' : '確認用途'}
          </button>
          <button
            type="button"
            className="finance-btn-secondary"
            disabled={purposeBusy}
            onClick={() => {
              setShowPurposeConversion(false);
              setPurposeError('');
            }}
          >
            取消
          </button>
        </div>
      </section>
    )}
    {isStaff && requiresSelection && !showRefundCorrection && !showPurposeConversion && <fieldset className="finance-selection-fieldset" disabled={selectionBusy || purposeBusy}>
      <legend>本次核銷款項</legend>
      {obligations.length ? obligations.map(item=><label key={item.identity}>
        <input type="checkbox" aria-label={`核銷款項 ${item.identity}`} checked={selectedIds.includes(item.identity)}
          onChange={()=>setChosenIds(ids=>ids.includes(item.identity)?ids.filter(id=>id!==item.identity):[...ids,item.identity])}/>
        {item.label || '月嫂應付款'} · 待付 {money(item.remaining_ntd)} · {item.due_date ?? '未定日期'}
      </label>) : <div>
        <p>本案目前沒有可選款項。
          {isStaff ? ' 若此出款實為客戶退款，可點擊上方【更正出款用途】切換；若為月嫂薪資，請至案件帳務確認服務條件與應付明細。' : ''}
          {canOpenCancellation
            ? ' 完全未服務可使用上方【取消結算】。已有服務而要提前結束時，請在案件資訊解除鎖定並修改服務天數及正式班表。'
            : ' 請回案件帳務確認正式款項資料。'}
        </p>
        {onViewCase && <button type="button" className="finance-btn-secondary" disabled={selectionBusy} onClick={() => requestLeave(() => onViewCase())}>查看本案帳務</button>}
      </div>}
    </fieldset>}
    {showPurposeConversion ? null : canCorrectToRefund && showRefundCorrection ? (
      <FinanceImportCorrectionForm
        rowIdentity={row.row_identity}
        sourceLabel={row.reference}
        bankAmount={row.amount_ntd}
        initialKind="client_refund"
        initialCaseNo={data.case_no}
        staff={[]}
        onPosted={onPosted}
        onBusyChange={reportBusy}
      />
    ) : isRefundReturn ? (
      <ClientRefundReturnReconciliationPanel caseNo={data.case_no} bankRowId={row.row_id} onPosted={onPosted} onBusyChange={onBusyChange} />
    ) : isReceipt ? (
      <ClientReceiptReconciliationPanel caseNo={data.case_no} requiredBankRowId={row.row_id}
        initialObligationId={requiresSelection ? undefined : target.obligation_identities[0]} onChanged={onPosted} onBusyChange={onBusyChange} />
    ) : isStaff && !staffTarget ? (
      <p className="finance-selection-hint">請先選擇核銷款項，再檢查核銷影響。</p>
    ) : staffTarget ? (
      <StaffPayoutRemediationWorkbench key={selectedIds.join('|')} target={staffTarget} financeImportRowId={row.row_id} sourceBank={row.bank} bankSource={row.staff_id == null ? row : {
        ...row, counterparty_name: staffIdentity.label(row.staff_id, row.counterparty_name, row.staff_union_no),
      }}
        requiresFundingSplit={data.scheme === 'split'}
        subsidySchemeConfirmed={subsidySchemeConfirmed}
        confirmPreview onPosted={onPosted} onBusyChange={reportBusy} />
    ) : (
      <CaseRefundReconciliation
        row={row}
        data={data}
        obligations={obligations}
        selectedIds={selectedIds}
        onSelectionChange={setChosenIds}
        initialKind={initialKind}
        onPosted={onPosted}
        reportBusy={reportBusy}
        selectionBusy={selectionBusy}
        onViewCase={onViewCase ? () => requestLeave(onViewCase) : undefined}
        previewOnMount={isSubsidyReturn && !requiresSelection && previewRefundOnMount}
      />
    )}
    </>}
  </section>;
}

export function FinanceCaseAccounting({initialCase='',embedded=false,revision:parentRevision=0,onChanged,onIdentity,bankReconciliation,reviewObligation,settlementFocus,onOpenGovernmentList}: {initialCase?:string;embedded?:boolean;revision?:number;onChanged?:(mode?:'snapshot')=>void;onIdentity?:(caseNo:string,name:string)=>void;onBank?:()=>void;onSubsidy?:(caseNo:string)=>void;onLegacy?:(caseNo:string)=>void;bankReconciliation?:{row:FinanceBankTransaction;onPosted:()=>void;onBusyChange:(busy:boolean)=>void;onViewCase?:()=>void;externalPurposeReview?:boolean;previewRefundOnMount?:boolean};reviewObligation?:string;settlementFocus?:'client_settlement'|'staff_payout';onOpenGovernmentList?:()=>void}){
 const staffIdentity = useStaffIdentityLabels();
 const views=useAdminOperationsViews();
 const {requestLeave}=useUnsavedNavigation();
 const[state,setState]=useState<{caseNo:string;data?:CaseAccounting;order?:OrderDetail;registry?:ClientRegistryDetail;accountView?:CaseVirtualAccountView;pricing?:CasePricing;pricingError?:string;error?:string;loading?:boolean}>({caseNo:initialCase,loading:true});
 const[recoveryRevision,setRecoveryRevision]=useState(0);
 const[recoveries,setRecoveries]=useState<StaffRecoveryView|null>(null);
 const[recoveryError,setRecoveryError]=useState('');
 const[recoveryTarget,setRecoveryTarget]=useState<{staffId:number;identity:string}|null>(null);

 const [showFullCase, setShowFullCase] = useState(false);
 const isSubsidyRefundReview = bankReconciliation?.row.classification_type === 'client_subsidy_return' && !showFullCase;
 const[revision,setRevision]=useState(0),[view,setView]=useState<'plan'|null>(null);
 useEffect(()=>{const controller=new AbortController();setRecoveries(null);setRecoveryError('');setRecoveryTarget(null);if(initialCase&&!isSubsidyRefundReview)void differenceResolutionClient.staff(initialCase,controller.signal).then(value=>{if(!controller.signal.aborted&&value.case_no===initialCase)setRecoveries(value);}).catch(error=>{if(!controller.signal.aborted)setRecoveryError(formatAccountingQueryError(error,'差額待查'));});return()=>controller.abort();},[initialCase,isSubsidyRefundReview,revision,recoveryRevision]);
 const[showSupplement,setShowSupplement]=useState(false);
 const[showAdvancedTools,setShowAdvancedTools]=useState(false);
 const[reconciliationBusy,setReconciliationBusy]=useState(false);
 const[editingOpen,setEditingOpen]=useState(false);
 const[showDifferencePanel,setShowDifferencePanel]=useState(false);
 useEffect(()=>{setShowDifferencePanel(false);setShowAdvancedTools(false);setShowSupplement(false);},[initialCase]);
 const[historicalMarker,setHistoricalMarker]=useState<HistoricalAccountingMarker|null>(null);
 const[confirmedMarker,setConfirmedMarker]=useState<{caseNo:string;marker:HistoricalAccountingMarker}|null>(null);
 const[markerConfirmOpen,setMarkerConfirmOpen]=useState(false);
 const[markerReason,setMarkerReason]=useState('');
 const[markerConfirmed,setMarkerConfirmed]=useState(false);
 const[markerBusy,setMarkerBusy]=useState(false);
 const[markerError,setMarkerError]=useState('');
 const markerCase=useRef(initialCase);
 const isRoot=sessionClient.getCurrentUser()?.is_root===true;
 useEffect(()=>{markerCase.current=initialCase;setHistoricalMarker(null);setConfirmedMarker(null);setMarkerConfirmOpen(false);setMarkerReason('');setMarkerConfirmed(false);setMarkerBusy(false);setMarkerError('');},[initialCase]);
 useEffect(()=>{if(!initialCase||confirmedMarker?.caseNo===initialCase)return;const controller=new AbortController();void monthlyAccountingClient.marker(initialCase,controller.signal).then(value=>{if(!controller.signal.aborted)setHistoricalMarker(value);}).catch(()=>{});return()=>controller.abort();},[initialCase,revision,confirmedMarker]);
 const[termsEditState,setTermsEditState]=useState({dirty:false,busy:false});
 const[pricingEditState,setPricingEditState]=useState({dirty:false,busy:false});
 const[adjustmentBusy,setAdjustmentBusy]=useState(false);
 const[payrollMismatchSource,setPayrollMismatchSource]=useState<{caseNo:string;revision:number}|null>(null);
 const[payrollPreviewRequest,setPayrollPreviewRequest]=useState<{caseNo:string;sequence:number}|null>(null);
 const[adjustmentSource,setAdjustmentSource]=useState<({caseNo:string;revision:number}&AdjustmentStatus)|null>(null);
 const reportAdjustmentStatus=useCallback((result:AdjustmentStatus|undefined)=>setAdjustmentSource(old=>{
   const current=old?.caseNo===initialCase&&old.revision===revision;
   if(!result)return current?null:old;
   if(current&&old.status===result.status&&old.reasonCode===result.reasonCode)return old;
   return {caseNo:initialCase,revision,...result};
 }),[initialCase,revision]);
 const reportPayrollMismatch=useCallback((mismatch:boolean)=>setPayrollMismatchSource(
   old=>mismatch?(old?.caseNo===initialCase&&old.revision===revision?old:{caseNo:initialCase,revision})
     :old?.caseNo===initialCase&&old.revision===revision?null:old,
 ),[initialCase,revision]);
 const[dueDateEditState,setDueDateEditState]=useState({dirty:false,busy:false});
 const[depositReversalEditState,setDepositReversalEditState]=useState({dirty:false,busy:false});
 const otherAccountingBusy=reconciliationBusy||termsEditState.busy||pricingEditState.busy||adjustmentBusy;
 const otherAccountingDraft=termsEditState.dirty||pricingEditState.dirty;
 const accountingBusy=otherAccountingBusy||dueDateEditState.busy||depositReversalEditState.busy;
 const accountingDraft=otherAccountingDraft||dueDateEditState.dirty||depositReversalEditState.dirty;
 const[pendingAccountingRefresh,setPendingAccountingRefresh]=useState(false);
 const[freshBankRow,setFreshBankRow]=useState<FinanceBankTransaction|null>(null);
  const[cancellationObservedRowId,setCancellationObservedRowId]=useState<number|null>(null);
 const[bankRefreshError,setBankRefreshError]=useState('');
 const reportReconciliationBusy=useCallback((busy:boolean)=>setReconciliationBusy(busy),[]);
 useEffect(()=>{bankReconciliation?.onBusyChange(accountingBusy);return()=>bankReconciliation?.onBusyChange(false);},[accountingBusy,bankReconciliation?.onBusyChange]);
 useEffect(()=>subscribeCaseAccountingChanges(caseNo=>{if(caseNo===initialCase)setPendingAccountingRefresh(true);}),[initialCase]);
 const lastParentRevision=useRef(parentRevision);
 useEffect(()=>{
   if(lastParentRevision.current===parentRevision)return;
   lastParentRevision.current=parentRevision;
   setPendingAccountingRefresh(true);
 },[parentRevision]);
 useEffect(()=>{if(pendingAccountingRefresh&&!accountingBusy&&!accountingDraft){setPendingAccountingRefresh(false);setRevision(v=>v+1);}},[pendingAccountingRefresh,accountingBusy,accountingDraft]);
 useEffect(()=>{
   if(!bankReconciliation)return;
   const controller=new AbortController();setFreshBankRow(null);setBankRefreshError('');
   void financeImportQueryClient.listBankTransactions({transaction_status:'all',row_id:bankReconciliation.row.row_id},{signal:controller.signal}).then(page=>{
     if(controller.signal.aborted)return;
     const row=page.items.find(item=>item.row_id===bankReconciliation.row.row_id);
     if(!row){setBankRefreshError('查無原銀行流水，請重新查詢。');return;}
     setFreshBankRow(row);
   }).catch(error=>{if(!controller.signal.aborted)setBankRefreshError(formatAccountingQueryError(error,'原流水的最新核銷款項讀取失敗，請重新查詢。'));});
   return()=>controller.abort();
 },[initialCase,bankReconciliation?.row.row_id,revision]);
 const[copied,setCopied]=useState(false);
 const section=useRef<HTMLElement>(null),returnScroll=useRef(0),returnFocus=useRef<HTMLElement|null>(null);
 const caseReadGeneration=useRef(0);
 useEffect(() => {
  const controller = new AbortController();
  const readGeneration = ++caseReadGeneration.current;
  setState(old => old.caseNo === initialCase ? { ...old, loading: true, error: undefined } : { caseNo: initialCase, loading: true });
  if (initialCase) void Promise.allSettled([
   financeAccountingClient.query(initialCase, controller.signal),
   ordersQueryClient.getOrderDetail(initialCase, { signal: controller.signal }),
   clientRegistryClient.query(initialCase, controller.signal, true),
   caseVirtualAccountClient.query(initialCase, controller.signal),
   accountingPricingClient.queryCase(initialCase),
  ]).then(([accounting, order, registry, accountView, pricing]) => {
   if (controller.signal.aborted || readGeneration !== caseReadGeneration.current) return;
   if (accounting.status === 'rejected') {
    const status = accounting.reason instanceof ApiHttpError ? accounting.reason.status : 0;
    setState({ caseNo: initialCase, error: status===404?'找不到此案件，請確認案件編號。':status===401?'登入已失效，請重新登入後查詢。':status===403?'目前沒有查閱帳務的權限。':formatAccountingQueryError(accounting.reason,'帳務資料暫時無法取得，請稍後重新查詢。') });
    return;
   }
   setState({
    caseNo: initialCase,
    data: accounting.value,
    order: order.status === 'fulfilled' ? order.value : undefined,
    registry: registry.status === 'fulfilled' ? registry.value : undefined,
    accountView: accountView.status === 'fulfilled' ? accountView.value : undefined,
    pricing: pricing.status === 'fulfilled' ? pricing.value : undefined,
    pricingError: pricing.status === 'rejected' ? casePricingReadError(pricing.reason) : undefined,
    loading: false,
   });
  });
  return () => controller.abort();
 }, [initialCase, revision]);
 useLayoutEffect(()=>{if(view!==null){section.current?.querySelector<HTMLElement>('.finance-case-subview h3')?.focus();return;}if(view===null&&returnFocus.current){const body=section.current?.closest('.drawer-body');if(body)body.scrollTop=returnScroll.current;const trigger=returnFocus.current;const target=trigger.isConnected?trigger:section.current?.querySelector('summary');target?.focus({preventScroll:true});returnFocus.current=null;}},[view,!!state.data]);
 useEffect(()=>{if(state.caseNo===initialCase&&state.data)onIdentity?.(initialCase,state.data.client_name);},[initialCase,state.caseNo,state.data,onIdentity]);
 const caseLoaded = state.caseNo === initialCase && state.data !== undefined;
 useLayoutEffect(() => {
   if (!settlementFocus || !caseLoaded) return;
   section.current?.querySelector<HTMLElement>(`[data-settlement-focus="${settlementFocus}"]`)?.focus();
 }, [caseLoaded, initialCase, settlementFocus]);
 function refresh(){setRevision(v=>v+1);onChanged?.();}
 function refreshAfterAccountingChange(){views.invalidateWorkbench();refresh();}
 function refreshAfterPricingEdit(){
   views.invalidateWorkbench();
   setPendingAccountingRefresh(true);
   onChanged?.();
 }
 function open(next:'plan'){returnFocus.current=document.activeElement instanceof HTMLElement?document.activeElement:null;returnScroll.current=section.current?.closest('.drawer-body')?.scrollTop??0;requestLeave(()=>setView(next));}
 function back(){requestLeave(()=>setView(null));}
 function copyVirtual(val:string){if(!val)return;if(typeof navigator!=='undefined'&&navigator.clipboard){void navigator.clipboard.writeText(val).then(()=>{setCopied(true);setTimeout(()=>setCopied(false),2000);});}}
 const data=state.caseNo===initialCase?state.data:undefined;
 const hasExistingBankEvidence=(data?.transactions.length??0)>0||(data?.bank_facts?.length??0)>0;
 useEffect(()=>{setMarkerConfirmed(false);},[data?.transactions,data?.bank_facts]);
 const displayedMarker=(confirmedMarker?.caseNo===initialCase?confirmedMarker.marker:null)??(historicalMarker?.case_no===initialCase?historicalMarker:null)??data?.historical_marker??null;
 const today=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
 if(!initialCase)return <p>請從案件清單選擇案件。</p>;
 const planEvent = data?.subsidy_plan?.events.at(-1);
 const fullSubsidy = data?.full_subsidy === true || data?.full_subsidy_eligibility === true;
 const noSubsidy = data?.subsidy_ntd === 0 && !fullSubsidy
  && !data.scheme_conflict && !data.scheme_pending_reason && !data.subsidy_pending_reason
  && noSubsidyRequired(data.collection_progress);
 const actionHints = data?.accounting_action_hints;
 const confirmationEvidenceChanged = actionHints?.subsidy_confirmation_evidence_changed === true;
 const directArrangement = data ? isDirectSubsidyArrangement(data) : false;
 const planConfirmed = Boolean(planEvent) || directArrangement;
 const projection = data?.scheme;
 const hasFormalSelection = projection === 'direct' ? directArrangement
   : planEvent?.scheme === projection;
 const selected = !noSubsidy && hasFormalSelection && !data?.scheme_conflict
   && (projection === 'split' || projection === 'advance' || projection === 'direct') ? projection : undefined;
 const schemeLabel = selected
  ? (data?.full_subsidy && selected !== 'advance' ? fullSubsidyPlanLabels[selected] : subsidyPlanLabels[selected])
  : '補助方案待確認';
 const noSubsidyLabel = state.order?.identity_status === '非市民'
  ? '非市民・無政府補助（不需設定補助方案）'
  : '無政府補助（不需設定補助方案）';
 const schemeSource = selected === 'direct' ? '人工確認'
   : !selected || planEvent?.scheme !== selected ? null
   : planEvent.source === 'receipt' ? '依正式客戶實收確認方案'
   : planEvent.source === 'bank' ? '依正式補助出款確認方案' : '人工確認';
 const dueDateServiceStart=state.order?.actual_start_date??state.order?.start_date;
 const canManageClientAccounting=sessionClient.getCurrentUser()?.capabilities?.includes('system.administration')===true;
 const clientRows: {item: CaseAccounting['client_items'][number]|undefined;stage:Stage|null}[] =
  data?.historical_stages
   ? data.client_items.filter(row=>row.direction==='receivable').map(item=>({item,stage:item.payment_stage??null}))
   : [
     ...stages.flatMap(stage=>{
      const items=data?.client_items.filter(row=>row.direction==='receivable'&&row.payment_stage===stage)??[];
      return (items.length?items:[undefined]).map(item=>({item,stage}));
     }),
     ...(data?.client_items??[]).filter(item=>item.direction==='receivable'&&!stages.some(stage=>stage===item.payment_stage))
      .map(item=>({item,stage:null})),
    ];
 const unallocatedClientTransactions=data?.transactions.filter(row=>row.item_identity==='unallocated')??[];
 const staffItems=data?.staff_items.filter(row=>row.direction==='payable')??[];
 const staffPayrollGroups = new Map<string, typeof staffItems>();
 const availabilityByObligation = new Map(data?.staff_accounting_availability?.flatMap(entry =>
  entry.obligation_identities.map(identity => [identity, entry] as const)));
 for (const item of staffItems) {
  const staffId = item.staff_id ?? availabilityByObligation.get(item.identity)?.staff_id;
  const key = staffId != null ? `staff:${staffId}` : `obligation:${item.identity}`;
  const group = staffPayrollGroups.get(key);
  if (group) group.push(item);
  else staffPayrollGroups.set(key, [item]);
 }
 const staffLabel = (person: { staff_id?: number | null; party: string; staff_union_no?: string | null }) =>
  person.party || person.staff_id != null ? staffIdentity.label(person.staff_id, person.party, person.staff_union_no) : '';
 const staffPeople = [...staffItems, ...(data?.staff_accounting_availability ?? [])];
 const orderLabels = state.order?.staff_display_label?.split('、') ?? [];
 const labelled = new Set([
  ...staffPeople.filter(person => person.staff_id != null).map(person => person.party),
  ...orderLabels.map(label => label.slice(label.indexOf(' ') + 1)),
 ]);
 const staff = [...new Set([
  ...staffPeople.map(person => person.staff_id != null || !labelled.has(person.party) ? staffLabel(person) : ''),
  ...orderLabels,
  ...(state.order?.staff_name?.split('、').filter(name => !labelled.has(name)) ?? []),
 ].map(name => name.trim()).filter(Boolean))].join('、');
 const pricingTotal=state.pricing?.case_no===initialCase ? state.pricing.impact.case_total_amount : null;
 const staffTransactions=data?.transactions.filter(row=>row.kind==='payout'||staffItems.some(s=>s.identity===row.item_identity))??[];
 const firstPayoutRecordByEvent = new Map<string, string>();
 for (const item of staffItems) {
  for (const transaction of staffTransactions.filter(row=>row.item_identity===item.identity)) {
   if (transaction.payout_event_identity && !firstPayoutRecordByEvent.has(transaction.payout_event_identity)) {
    firstPayoutRecordByEvent.set(transaction.payout_event_identity, transaction.identity);
   }
  }
 }
 const staffPayableTotal=staffItems.reduce((sum,item)=>sum+item.expected_ntd,0);
 const staffPaidTotal=staffItems.reduce((sum,item)=>sum+item.actual_ntd,0);
 const staffRemainingTotal=staffItems.reduce((sum,item)=>sum+(item.remaining_ntd??Math.max(0,item.expected_ntd-item.actual_ntd)),0);
 const isEstablishedUnserved=state.order?.order_status==='成立後未服務';
 const reportedCaseTotal = data?.case_total_ntd;
 const caseTotal = isEstablishedUnserved ? staffPayableTotal
  : (reportedCaseTotal ?? pricingTotal ?? 0);
 const quotedStaffAmount = state.pricing?.case_no === initialCase ? state.pricing.impact.staff_total_amount : null;
 const staffEstimate = isEstablishedUnserved ? staffPayableTotal : data?.historical_stages ? null : quotedStaffAmount;
 const staffAvailability = data?.staff_accounting_availability ?? [];
 const ongoingReasons = [...new Set(data?.ongoing_blocking_reasons ?? [])];
 const payrollMembersPending = staffAvailability.some(item => item.status === 'not_established');
 const payrollMismatch = payrollMismatchSource?.caseNo===initialCase && payrollMismatchSource.revision===revision;
 const payrollNeedsReview = !isEstablishedUnserved && (actionHints?.payroll_review_required === true || payrollMismatch);
 const payrollCaseHistorical = data?.historical_stages === true;
 const currentAdjustment = adjustmentSource?.caseNo===initialCase && adjustmentSource.revision===revision
  ? adjustmentSource : null;
 const payrollHistoricalUnconfirmed = payrollCaseHistorical && currentAdjustment?.status !== 'ready';
 const payrollHistoricalFrozen = payrollCaseHistorical && currentAdjustment?.status === 'blocked'
  && currentAdjustment.reasonCode === 'payroll_frozen_difference_requires_review';

 const refundItems = data?.client_items.filter(row => row.direction === 'payable').map(row => {
  const remaining = row.remaining_ntd == null ? null : BigInt(row.remaining_ntd);
  const rootSettled = row.root_settled_ntd != null && BigInt(row.root_settled_ntd) > 0n && remaining === 0n;
  return {row, remaining, isSettled: rootSettled || (row.settled ?? (remaining === 0n)), rootSettled};
 }) ?? [];
 const generalRefundItems = refundItems.filter(({row}) => row.obligation_type !== 'subsidy_return');
 const subsidyRefundItems = refundItems.filter(({row}) => row.obligation_type === 'subsidy_return');
 const summarizeRefunds = (items: typeof refundItems, empty: string) => {
  const openItems = items.filter(item => !item.isSettled);
  const total = openItems.reduce((sum, {remaining}) =>
   remaining !== null && remaining > 0n ? sum + remaining : sum, 0n);
  if (openItems.some(item => item.remaining === null)) {
   return total > 0n ? `${money(total)}（部分餘額缺失）` : '待確認（餘額缺失）';
  }
  return total > 0n ? money(total) : openItems.length ? '結清狀態待核對'
   : items.length ? '已結清' : empty;
 };

 const staffSubsidyPortions = selected === 'split' ? staffItems.flatMap(item =>
  (item.funding_portions ?? []).filter(portion => portion.funding_kind === 'subsidy' && portion.amount_ntd > 0)
   .map(portion => ({item, portion})),
 ) : [];
 const hasFormalSubsidyRefund = subsidyRefundItems.length > 0;
 const subsidyEstimate = data?.subsidy_payments?.find(payment => payment.source === 'estimate' && payment.amount_ntd > 0
  && ((selected === 'split' && staffSubsidyPortions.length === 0 && payment.recipient === 'staff')
   || (selected === 'advance' && !hasFormalSubsidyRefund && payment.recipient === 'client')));
 const estimatedSubsidyNtd = subsidyEstimate?.amount_ntd ?? data?.subsidy_ntd ?? null;
 const subsidyPlanVersion = data?.subsidy_plan?.version ?? 0;
 const hasPositiveSubsidy = data?.subsidy_ntd != null && data.subsidy_ntd > 0;
 const orderStatus=state.order?.order_status;
 const subsidyRefundPending = actionHints?.subsidy_refund_pending === true;
 const unpaidRefundAmount = actionHints?.unpaid_subsidy_refund_ntd;
 const reconfirmationRequired = actionHints?.subsidy_reconfirmation_required === true;
 const subsidyRefundSummary = summarizeRefunds(subsidyRefundItems, subsidyRefundPending ? '尚無正式退款' : '目前無退款');
 const generalRefundSummary = summarizeRefunds(generalRefundItems, '目前無退款');
 const showUnassignedSubsidyEstimate = !selected && hasPositiveSubsidy;

 const virtualAccount=state.registry?.finance?.values?.virtual_account??null;
 const isImportedVirtual=virtualAccount!==null && state.accountView?.imported_virtual_accounts?.length===1 && state.accountView.imported_virtual_accounts[0]===virtualAccount;
 const hasMultipleImported=(state.accountView?.imported_virtual_accounts?.length??0)>1;
 const refundBankCode=state.registry?.beclass?.values?.refund_bank_code??null;
 const refundAccountNo=state.registry?.beclass?.values?.refund_account_no??null;
 const refundAccountStatus=state.registry?.beclass?.values?.refund_account_status??null;
 const refundName=state.registry?.beclass?.values?.name??state.registry?.client?.values?.name??data?.client_name??'';
 const contactPhone=state.registry?.beclass?.values?.phone??state.registry?.client?.values?.phone??null;
 const showRefundAccountRow = refundItems.length === 0 && Boolean(refundBankCode || refundAccountNo);
 const multiBirthCount=state.registry?.beclass?.status==='ready'?state.registry.beclass.values?.multi_birth_count:null;
 const renderRefundRows = (items: typeof refundItems) => items.map(({row, remaining, isSettled, rootSettled}) => {
            const isSubsidyReturn = row.obligation_type === 'subsidy_return';
            const itemTransactions = (data?.transactions ?? []).filter(transaction => transaction.item_identity === row.identity);
            const isOriginalSubsidyRefund = isSubsidyReturn && (directArrangement || selected === 'split');
            return (
              <tr key={row.identity} className={isSubsidyReturn ? 'finance-subsidy-refund-row' : undefined}>
                <td>
                  {isSubsidyReturn && <span className="finance-tag-imported">退款</span>}
                  <strong>{isOriginalSubsidyRefund ? '原補助退款紀錄' : isSubsidyReturn ? '補助款退還客戶' : '客戶退款'}</strong>
                  <small>{row.party || refundName} · {row.label}</small>
                </td>
                <td>
                  <span>{row.due_date ?? '日期待確認'}</span>
                  {!isOriginalSubsidyRefund && <small>{isSettled ? '已結算' : '案件結束結算'}</small>}
                </td>
                <td>{isOriginalSubsidyRefund ? <span>原退款 {money(row.expected_ntd)}</span> : money(row.expected_ntd)}</td>
                <td>
                  <span>已退 {money(row.actual_ntd)}</span>
                  {isSettled ? (
                    <small className="finance-paid">{rootSettled ? 'Root 已結清（非銀行核銷）' : '已結清'}</small>
                  ) : (
                    <small>{remaining === null ? '待退 待確認（餘額缺失）' : `待退 ${money(remaining)}`}</small>
                  )}
                </td>
                <td>
                  {itemTransactions.length > 0 ? (
                    <>
                      <span>{itemTransactions[0].occurred_on} · {itemTransactions[0].bank === 'manual' ? '人工補登' : itemTransactions[0].bank === 'taishin' ? '台新銀行' : itemTransactions[0].bank === 'sinopac' ? '永豐銀行' : receiptSource(itemTransactions[0].bank)}</span>
                      {itemTransactions[0].bank_amount_ntd != null && <small>整筆銀行實付 {money(itemTransactions[0].bank_amount_ntd)}；內扣手續費 {money(itemTransactions[0].transfer_fee_ntd)}</small>}
                      {(itemTransactions.length > 1 || (isSubsidyReturn && selected === 'advance')) && (
                        <details>
                          <summary>{isSubsidyReturn && selected === 'advance' ? '查看退款核銷紀錄' : `${itemTransactions.length} 筆退款`}</summary>
                          {itemTransactions.map(t => (
                            <p key={t.identity}>{t.occurred_on} · {t.amount_ntd < 0 ? '沖正' : t.bank === 'manual' ? '人工補登' : '退款'} · {t.amount_ntd < 0 ? '沖正金額' : '已核銷'} {money(t.amount_ntd)}{t.bank_amount_ntd != null && <>；整筆銀行實付 {money(t.bank_amount_ntd)}；內扣手續費 {money(t.transfer_fee_ntd)}</>}</p>
                          ))}
                        </details>
                      )}
                    </>
                  ) : (
                    <div>
                      <span>{refundBankCode ? formatBankDisplay(refundBankCode) : '未登記退款銀行'}</span>
                      <small className="finance-mono-text">{refundAccountNo || '待補齊帳號'}</small>
                    </div>
                  )}
                </td>
                <td>
                  {isSettled ? (
                    <span className="finance-paid">{row.actual_ntd > 0 && row.actual_ntd >= row.expected_ntd ? '已完成退款' : '已結清'}</span>
                  ) : remaining === 0n ? (
                    <span>結清狀態待核對</span>
                  ) : isOriginalSubsidyRefund ? (
                    <span>唯讀查閱</span>
                  ) : remaining === null ? (
                    <span>待核對</span>
                  ) : refundAccountStatus === 'complete' ? (
                    <span>待出款（帳戶齊全）</span>
                  ) : (
                    <span className="finance-diff-under">帳戶待補齊</span>
                  )}
                </td>
                <td>
                  <div className="finance-case-period-actions">
                    <span>—</span>
                  </div>
                </td>
              </tr>
            );
        });

 return <section ref={section} className="case-accounting finance-compact-case" aria-label="案件帳務內容">
 {data&&<header className="finance-case-status-header" aria-label="案件狀態與客戶摘要">
   {!embedded?<h2>{data.case_no} · {data.client_name}</h2>:<span className="finance-client-name-chip">{data.client_name}</span>}
   {orderStatus&&<span className={orderStatusBadgeClass(orderStatus)}>{orderStatus}</span>}
 </header>}
 {bankReconciliation&&!showFullCase&&<BankTransactionFacts row={freshBankRow??bankReconciliation.row} />}
 {state.error&&<FeedbackBanner variant="error">{state.error}</FeedbackBanner>}{state.loading&&<FeedbackBanner variant="status">正在讀取案件資料…</FeedbackBanner>}{state.error&&<button type="button" className="finance-btn-secondary finance-case-retry" onClick={()=>setRevision(v=>v+1)}>重新讀取案件</button>}
 {data && !data.historical_marker && (data.ongoing_completed === true || ongoingReasons.length > 0) &&
  <FeedbackBanner variant={data.ongoing_completed === true ? "success" : "warning"} role="status">{data.ongoing_completed ? '整案已結清' : '本案尚未結清'}</FeedbackBanner>}
 {data&&!isSubsidyRefundReview&&<div className="finance-case-action-bar" aria-label="案件主要操作">
   <button type="button" className="finance-btn-primary" aria-expanded={editingOpen} disabled={accountingBusy} onClick={()=>editingOpen?requestLeave(()=>setEditingOpen(false)):setEditingOpen(true)}>調整服務與計價參數</button>
   {(!bankReconciliation||showFullCase)&&!settlementFocus&&<button type="button" className="finance-btn-secondary" aria-expanded={showDifferencePanel} onClick={()=>setShowDifferencePanel(open=>!open)}>{showDifferencePanel?'收合差額調整':'差額調整'}</button>}
 </div>}
 {data&&!isSubsidyRefundReview&&displayedMarker?<section className="finance-case-block" aria-label="歷史結案狀態">
  <FeedbackBanner variant="success">已由 {displayedMarker.actor} 於 {displayedMarker.created_at} 標記為{data.historical_stages?'歷史結案':'帳務結案'}{displayedMarker.reason?<>，原因：{displayedMarker.reason}</>:null}</FeedbackBanner>
 </section>:null}
 {data&&!isSubsidyRefundReview&&((!bankReconciliation||showFullCase)||(!displayedMarker&&isRoot&&(data.accounting_close_eligible??data.historical_stages)))&&
 <details className="finance-case-block finance-case-advanced-tools" open={showAdvancedTools}>
  <summary onClickCapture={event=>{
   event.preventDefault();
   if(markerBusy)return;
   if(showAdvancedTools&&showSupplement)requestLeave(()=>setShowAdvancedTools(false));
   else setShowAdvancedTools(open=>!open);
  }}>進階／歷史操作</summary>
  <div className="finance-case-block-body" hidden={!showAdvancedTools}>
   {(!bankReconciliation||showFullCase)&&<button type="button" className="finance-btn-secondary" aria-expanded={showSupplement} onClick={()=>showSupplement?requestLeave(()=>setShowSupplement(false)):setShowSupplement(true)}>{showSupplement?'收合補登':'手動補登款項'}</button>}
   {showSupplement && (
   <CaseManualSupplementWorkbench key={initialCase}
     caseNo={initialCase}
     clientItems={data.client_items}
     staffItems={data.staff_items}
     initialStaffObligation={reviewObligation}
     subsidyNtd={data.subsidy_ntd ?? 0}
     onSuccess={updated => {
       caseReadGeneration.current += 1;
       setState(old => old.caseNo === initialCase ? { ...old, data: updated, loading: false, error: undefined } : old);
       // The receipt already includes the authoritative case projection. A
       // list refresh can wait until the drawer closes; no duplicate case query.
       views.invalidateFinance();
       setRecoveryRevision(value=>value+1);
       onChanged?.('snapshot');
     }}
     onClose={() => setShowSupplement(false)}
   />
 )}
   {!displayedMarker&&isRoot&&(data.accounting_close_eligible??data.historical_stages)&&<section className="finance-case-block" aria-label="歷史結案操作">
  {!markerConfirmOpen?<button type="button" className="finance-btn-secondary" onClick={()=>{
   setMarkerReason('');setMarkerConfirmed(false);setMarkerError('');setMarkerConfirmOpen(true);
  }}>{data.historical_stages?'標記歷史結案（Root）':'標記帳務結案（Root）'}</button>:<>
   <p>Root 將逐筆結清未清金額。原實收、實付與銀行紀錄保留，不會退款、出款或補造銀行核銷。</p>
   {hasExistingBankEvidence&&<p>本案已有既有的交易／銀行紀錄，請確認後再結案。</p>}
   <label>結案原因（選填）<input maxLength={500} value={markerReason} onChange={event=>{
    setMarkerReason(event.target.value);setMarkerConfirmed(false);
   }}/></label>
   <label><input type="checkbox" checked={markerConfirmed} onChange={event=>setMarkerConfirmed(event.target.checked)}/>
    {hasExistingBankEvidence?'我確認保留原交易與銀行紀錄並標記結案':data.historical_stages?'確認查無銷帳證據，將移出進行中案件與帳務統計':'我確認標記本案帳務結案'}
   </label>
   {markerError&&<p role="alert">{markerError}</p>}
   <button type="button" className="finance-btn-secondary" disabled={!markerConfirmed||markerBusy} onClick={async()=>{
    setMarkerBusy(true);setMarkerError('');
    try{
     const sourceVersions=Object.fromEntries([...data.client_items,...data.staff_items].map(item=>[item.identity,item.version]));
     const marker=await monthlyAccountingClient.mark(data.case_no,markerReason.trim(),sourceVersions,crypto.randomUUID(),hasExistingBankEvidence);
     views.invalidateFinance();
     if(markerCase.current!==data.case_no)return;
     setConfirmedMarker({caseNo:data.case_no,marker});
     setHistoricalMarker(marker);
     setMarkerConfirmOpen(false);
     refreshAfterAccountingChange();
    }catch(error){
     if(markerCase.current!==data.case_no)return;
     if(error instanceof ApiHttpError&&error.code==='historical_accounting_has_bank_transactions'){
      setMarkerConfirmed(false);
      setMarkerError('本案有交易或銀行紀錄，請核對重讀後的資料，再勾選確認。');
      refresh();
     }else{
      setMarkerError('標記未完成，請重新讀取案件後再確認。');
     }
    }finally{
     if(markerCase.current===data.case_no)setMarkerBusy(false);
    }
   }}>確認標記結案</button>
   <button type="button" className="finance-btn-secondary" disabled={markerBusy} onClick={()=>setMarkerConfirmOpen(false)}>取消</button>
  </>}
 </section>}
  </div>
 </details>}
 {data&&!isSubsidyRefundReview&&editingOpen&&<section className="finance-case-block finance-case-edit-tools" aria-label="服務與計價參數">
   <div className="finance-case-block-body">
     {bankReconciliation&&<p>儲存成功後，請重新核對本案帳務與原銀行流水，再進行核銷。</p>}
     <div className="finance-case-edit-grid">
       <section className="finance-case-edit-column" aria-label="服務條件">
         <h4>服務條件（天數／起訖／樓層費）</h4>
         <fieldset disabled={reconciliationBusy||pricingEditState.busy}>
           {state.registry?.order_terms.status==='ready'&&state.registry.order_terms.data?
             <OrderTermsMutationPanel key={initialCase} caseNo={initialCase} query={state.registry.order_terms.data} fromRegistry onObserved={()=>setPendingAccountingRefresh(true)} onEditStateChange={setTermsEditState}/>:
             <p>目前無法讀取正式服務條件，請重新查詢案件後再更正。</p>}
         </fieldset>
       </section>
       <section className="finance-case-edit-column" aria-label="計價與補助參數">
         <h4>計價與補助參數（身分／胎數／時薪）</h4>
         <fieldset disabled={reconciliationBusy||termsEditState.busy}>
           <AccountingParametersDrawer key={initialCase} caseNo={initialCase} isOpen inline
             onClose={()=>setEditingOpen(false)} initialPricing={state.pricing}
             onEditStateChange={setPricingEditState} onCommitted={refreshAfterPricingEdit}/>
         </fieldset>
       </section>
     </div>
   </div>
 </section>}
 {data&&bankReconciliation&&!showFullCase&&<fieldset style={{border:0,padding:0,margin:0,minWidth:0}} disabled={termsEditState.busy||termsEditState.dirty||pricingEditState.busy||pricingEditState.dirty||(pendingAccountingRefresh&&!reconciliationBusy)}>
   {cancellationObservedRowId===bankReconciliation.row.row_id&&<FeedbackBanner variant="warning" role="status">取消結算已完成，請核對原流水與最新款項。</FeedbackBanner>}
   {bankRefreshError?<FeedbackBanner variant="error">{bankRefreshError}<button type="button" className="finance-btn-secondary finance-case-retry" onClick={refresh}>重新查詢原流水</button></FeedbackBanner>:!freshBankRow||freshBankRow.row_id!==bankReconciliation.row.row_id||state.loading?<FeedbackBanner variant="status">正在同步帳務與原流水的核銷款項…</FeedbackBanner>:freshBankRow.status==='posted'?<FeedbackBanner variant="success">原流水已核銷，請查看最新案件帳務。</FeedbackBanner>:<CaseBankReconciliation key={`${freshBankRow.row_identity}:${revision}`} data={data} subsidySchemeConfirmed={selected !== undefined} {...bankReconciliation} row={freshBankRow} onPosted={()=>{views.invalidateWorkbench();bankReconciliation.onPosted();}} refundAccountNo={refundAccountNo} refundName={refundName} onBusyChange={reportReconciliationBusy} onViewCase={bankReconciliation.onViewCase??(()=>setShowFullCase(true))} onCancellationObserved={()=>{views.invalidateWorkbench();setCancellationObservedRowId(freshBankRow.row_id);setPendingAccountingRefresh(true);onChanged?.();}}/>}
 </fieldset>}
 {data&&(!bankReconciliation||showFullCase)&&<><div hidden={view!==null}>
 <OrderAttributionFundingReview key={initialCase} caseNo={initialCase} revision={revision} onSaved={refreshAfterAccountingChange} />
 {showFullCase&&bankReconciliation&&(
   <div className="finance-reconciliation-return-banner">
     <div>
       <span className="finance-empty-badge" style={{marginRight:'8px'}}>正在核對銀行流水</span>
       <span style={{fontSize:'0.88rem',fontWeight:600,color:'var(--md-sys-color-on-surface,#1e1b19)'}}>
         {bankReconciliation.row.bank==='sinopac'?'永豐銀行':'台新銀行'} · {bankReconciliation.row.transaction_date??'日期未提供'} · {bankReconciliation.row.reference} · {money(bankReconciliation.row.amount_ntd)}
       </span>
     </div>
     <button type="button" className="finance-btn-action-primary" onClick={()=>requestLeave(()=>{setShowFullCase(false);refresh();})}>
       返回核對交易
     </button>
   </div>
 )}
 <CancellationSettlementAccounting key={revision} data={data} />
 {(settlementFocus || showDifferencePanel) && <div data-settlement-focus={settlementFocus ?? 'client_settlement'} tabIndex={-1}>
   <AccountingDifferencePanel key={`${initialCase}:${settlementFocus ?? 'inline'}`} caseNo={initialCase}
     initialOwner={settlementFocus === 'staff_payout' ? (data.staff_items.some(item => item.direction === 'receivable' && !item.settled) ? 'staff' : 'payroll') : 'client'}
     refreshVersion={revision} onChanged={refreshAfterAccountingChange} />
 </div>}
 <AccountingParametersCard
   caseNo={initialCase}
   pricing={state.pricing}
   pricingError={state.pricingError}
   onRetryPricing={()=>setPendingAccountingRefresh(true)}
   multiBirthCount={multiBirthCount}
   customerAmountNtd={data.net_customer_amount_ntd ?? data.customer_amount_ntd ?? data.receivable_ntd}
   staffAmountNtd={isEstablishedUnserved?staffPayableTotal:data.staff_receivable_ntd}
   caseTotalNtd={caseTotal}
 />
 <UnsettledAccountingAdjustment key={`unsettled:${initialCase}`} caseNo={initialCase}
   revision={revision} disabled={accountingBusy||accountingDraft||state.loading===true||pendingAccountingRefresh}
   onBusyChange={setAdjustmentBusy} onApplied={refreshAfterPricingEdit}
   onPayrollMismatch={reportPayrollMismatch} onAdjustmentStatus={reportAdjustmentStatus}
   previewRequest={payrollPreviewRequest?.caseNo===initialCase?payrollPreviewRequest.sequence:0} />
 <dl className="finance-compact-facts" aria-label="案件精簡摘要">
   <div><dt>客戶姓名</dt><dd>{data.client_name||'待確認'}</dd></div>
   <div><dt>相關月嫂</dt><dd>{staff||'待確認'}</dd></div>
   <div><dt>實際開始</dt><dd>{state.order?.actual_start_date??'待確認'}</dd></div>
   <div><dt>實際結束</dt><dd>{state.order?.actual_end_date??'待確認'}</dd></div>
   <div><dt>聯絡電話</dt><dd>{contactPhone||'未留存'}</dd></div>
   <div>
     <dt>專屬虛擬帳號</dt>
     <dd>{virtualAccount ? (
       <span className="finance-account-mono-group">
         <strong className="finance-mono-text">{virtualAccount}</strong>
         <button type="button" className="finance-copy-chip" onClick={()=>copyVirtual(virtualAccount)} aria-label="複製專屬虛擬帳號">{copied?'已複製':'複製'}</button>
       </span>
     ) : '無'}</dd>
   </div>
 </dl>
 <details className="finance-reconciliation-card" aria-label="銀行對帳與帳戶資訊">
   <summary>銀行對帳與退款帳戶資訊{(!virtualAccount||refundAccountStatus!=='complete')&&<span className="finance-tag-warn">帳戶資料未齊</span>}{contactPhone&&<span className="finance-reconciliation-phone">聯絡電話：{contactPhone}</span>}</summary>
   <dl className="finance-reconciliation-grid">
     <div className="finance-reconciliation-item">
       <dt>永豐專屬虛擬帳號</dt>
       <dd>
         {virtualAccount ? (
           <div className="finance-account-mono-group">
             <strong className="finance-mono-text" data-testid="virtual-account-display">{virtualAccount}</strong>
             <button type="button" className="finance-copy-chip" onClick={()=>copyVirtual(virtualAccount)} aria-label="複製虛擬帳號">{copied ? '已複製' : '複製'}</button>
             {isImportedVirtual && <span className="finance-tag-imported" title="人工匯入指定之虛擬帳號">匯入</span>}
             {hasMultipleImported && <span className="finance-tag-warn" title="名冊存在多筆匯入虛擬帳號，請確認">多筆衝突</span>}
           </div>
         ) : (
           <span className="finance-missing-text" data-testid="virtual-account-missing">尚未設定 / 無虛擬帳號</span>
         )}
       </dd>
     </div>
     <div className="finance-reconciliation-item">
       <dt>退款銀行與分行</dt>
       <dd>
         {refundBankCode ? (
           <span className="finance-bank-text" data-testid="refund-bank-display">{formatBankDisplay(refundBankCode)}</span>
         ) : (
           <span className="finance-missing-text" data-testid="refund-bank-missing">待補齊 / 未填寫銀行代碼</span>
         )}
       </dd>
     </div>
     <div className="finance-reconciliation-item">
       <dt>退款帳號</dt>
       <dd>
         {refundAccountNo ? (
           <strong className="finance-mono-text" data-testid="refund-account-display">{refundAccountNo}</strong>
         ) : (
           <span className="finance-missing-text" data-testid="refund-account-missing">待補齊 / 未填寫帳號</span>
         )}
       </dd>
     </div>
     <div className="finance-reconciliation-item">
       <dt>退款戶名／登錄狀態</dt>
       <dd>
         <div className="finance-status-group">
           <span>{refundName || '待確認'}</span>
           {refundAccountStatus === 'complete' ? (
             <span className="finance-badge-complete">已登錄完整</span>
           ) : (refundBankCode || refundAccountNo) ? (
             <span className="finance-badge-partial">資料未齊全</span>
           ) : (
             <span className="finance-badge-incomplete">未填寫</span>
           )}
         </div>
       </dd>
     </div>
   </dl>
   <div className="finance-reconciliation-footer">
     <small>銀行對帳單未配對時，可比對永豐入帳銷帳編號與本案虛擬帳號，或核對退款帳號與戶名。缺少帳號時可至客戶名冊補齊。</small>
   </div>
 </details>
 <details className="finance-case-block" aria-label="客戶帳務" open><summary>01　客戶帳務（收款與補助退還）</summary><div className="finance-case-block-body">
 <div className="finance-accounting-equation" aria-label="客戶應付與補助對帳">
   <div className="finance-staff-summary-card">
     <small>客戶實質應付（淨負擔）</small><strong>{money(data.client_net_payable_ntd)}</strong>
     {selected==='advance'&&<small>代墊 − 補助退還</small>}
   </div>
   <span aria-hidden="true">＋</span>
   <div className="finance-staff-summary-card">
     <small>本案補助金額</small><strong>{money(data.subsidy_ntd)}</strong>
     {selected&&<small>{{split:'由台新轉付月嫂',advance:'由台新退還客戶',direct:'政府直接發放'}[selected]}</small>}
   </div>
   <span aria-hidden="true">＝</span>
   <div className="finance-staff-summary-card"><small>案件總金額</small><strong>{money(data.case_total_ntd)}</strong></div>
 </div>
 {[...new Set([
  ...(data.accounting_pending_reasons??[]).filter(reason=>data.historical_stages||reason==='subsidy_coverage_stage_ambiguous'),
  ...ongoingReasons.filter(reason=>!isStaffSettlementReason(reason)),
 ])].map(reason=><FeedbackBanner key={reason} variant="warning" role="status">{formatAccountingReasonForUser(reason)}</FeedbackBanner>)}
 {data.historical_stages&&<>
  {data.full_subsidy&&!data.scheme_conflict&&<p>全額補助／免自備，客戶應付 {money(data.customer_amount_ntd)}</p>}
  {!!data.pending_bank_row_identities?.length&&<section aria-label="本案銀行收付款待核對"><p>原銀行來源待核對，尚未認列本案實收或實付。</p><p>共 {data.pending_bank_row_identities.length} 筆待核對。</p></section>}
  {!!data.stale_payment_evidence_identities?.length&&<section aria-label="歷史付款證據待核對"><p>歷史付款證據已過期待核對</p><p>共 {data.stale_payment_evidence_identities.length} 筆待核對。</p></section>}
  {clientRows.length===0&&<p>{data.full_subsidy&&!data.scheme_conflict?'尚無期款資料；免自備判定不代表原款已付或帳務結清。':'尚無期款資料，原期款與收付仍待核對。'}</p>}
 </>}
 {(clientRows.length>0||subsidyRefundItems.length>0)&&<div className="finance-table-container" tabIndex={0} role="region" aria-label="客戶收款與補助退款明細"><table className="finance-table finance-case-periods"><thead><tr><th>項目</th><th>到期／退款日</th><th>應繳／應退</th><th>實收／實退・餘額</th><th>入出款紀錄</th><th>核銷狀態</th><th>操作</th></tr></thead><tbody>{clientRows.map(({item,stage})=>{
 const exempt=stage!==null&&!data.scheme_conflict&&(data.full_subsidy===true||data.zero_stages?.includes(stage)===true);
 const expected=item?.collection_expected_ntd??item?.expected_ntd??(exempt?0:null),actual=item?.actual_ntd??(exempt?0:null),remaining=item?(item.collection_remaining_ntd??item.remaining_ntd):exempt?0:null;
 const exemptZero=expected===0&&remaining===0&&(actual??0)===0;
 const projectedZero=item?.collection_remaining_ntd===0&&item.remaining_ntd!=null&&item.remaining_ntd>0;
 const receipts=item?data.transactions.filter(row=>row.item_identity===item.identity).slice().sort((a,b)=>b.occurred_on.localeCompare(a.occurred_on)):[];
 const name=stage===null?item?.label??'期別待確認':collectionStageLabels[stage];
 const dueDateAction=stage==='first'&&item&&item.has_payment===false&&!data.historical_stages
  &&canManageClientAccounting&&dueDateServiceStart&&item.due_date!==dueDateServiceStart
  &&clientRows.filter(row=>row.stage==='first'&&row.item).length===1;
 return <tr key={item ? `item:${item.identity}` : `stage:${stage}`} data-payment-stage={stage??undefined} data-payment-identity={item?.identity} className={stage!==null&&data.collection_progress?.stage===stage?'is-current':''}>
  <td><strong>{name}</strong>{stage==='deposit'&&<small>含樓層／其他費用</small>}{data.historical_stages&&item&&stage===null&&<small>期別待確認</small>}</td>
  <td>{item?.due_date??(!data.historical_stages&&expected===0?'不需繳納':item?'日期待確認':'尚未建帳')}{remaining!=null&&remaining>0&&item?.due_date&&<small>{item.due_date>today?'未到期':item.due_date===today?'今日到期':'逾期'}</small>}</td>
  <td>{money(expected)}</td><td>{exemptZero?<span>免繳</span>:<><span>已收 {money(actual)}</span>{remaining===0?<small className="finance-paid">{expected===0?'免繳':(item?.root_settled_ntd??0)>0?'Root 已結清':item?.payment_evidence?'依歷史證據結清':projectedZero?'自備款已繳齊':item?.subsidy_covered_ntd!=null&&item.subsidy_covered_ntd>0?'已結清':'已繳齊'}</small>:<small>待收 {money(remaining)}</small>}{item?.subsidy_covered_ntd!=null&&item.subsidy_covered_ntd>0&&<small>補助抵充 {money(item.subsidy_covered_ntd)}</small>}{item?.noncash_ntd!=null&&item.noncash_ntd>0&&<small>非現金結清 {money(item.noncash_ntd)}</small>}</>}</td>
  <td>{receipts.length?<>{receipts.map(row=><p key={row.identity}><span>{row.occurred_on} · {receiptSource(row.bank)}</span> · {row.kind==='reversal'||row.amount_ntd<0?'沖正':'入帳'} · {money(row.amount_ntd)}</p>)}</>:<span>{item?.payment_evidence==='historical_paid'?'歷史已付證據，非銀行入帳':item?.payment_evidence==='historical_settled'?'歷史結清證據，非銀行入帳':expected===0?'免繳':item||exempt?'尚無已核銷入帳':'尚未建帳'}</span>}{item?.payment_date&&<small>歷史付款證據日期 {item.payment_date}</small>}</td>
  <td>{remaining===0?(exemptZero?'—':(item?.subsidy_covered_ntd??0)>0||(item?.noncash_ntd??0)>0?'已結清':'款項已結清'):remaining!=null?'待收款':'待確認'}</td><td>{dueDateAction&&item&&dueDateServiceStart
   ? <ClientFirstDueDateAdjustment key={`${initialCase}:${item.identity}`} caseNo={initialCase} identity={item.identity}
       dueDate={item.due_date} serviceStartDate={dueDateServiceStart} revision={revision}
       disabled={otherAccountingBusy||otherAccountingDraft||depositReversalEditState.busy||depositReversalEditState.dirty||state.loading===true}
       onEditState={setDueDateEditState} onCommitted={fresh=>{
         setState(old=>old.caseNo===fresh.case_no?{...old,data:fresh}:old);
         refreshAfterAccountingChange();
       }}/>: '—'}</td>
 </tr>;
 })}{renderRefundRows(subsidyRefundItems)}</tbody></table></div>}
 {canManageClientAccounting&&<ClientDepositReversal key={initialCase} caseNo={initialCase} revision={revision}
   disabled={otherAccountingBusy||otherAccountingDraft||dueDateEditState.busy||dueDateEditState.dirty||state.loading===true}
   onEditState={setDepositReversalEditState} onCommitted={fresh=>{
     setState(old=>old.caseNo===fresh.case_no?{...old,data:fresh}:old);
     refreshAfterAccountingChange();
   }}/>}
 {unallocatedClientTransactions.length>0&&<section aria-label="期別待確認的原收付款"><p>以下原收付款尚未分配到期款，保留原來源供核對。</p>{unallocatedClientTransactions.map(row=><p key={row.identity}>{row.occurred_on} · {receiptSource(row.bank)} · {unallocatedPaymentLabel(row.kind)} · {money(row.amount_ntd)}</p>)}</section>}
 {subsidyRefundPending && <>
   <div className="finance-refund-summary-bar">補助退款待結：<strong>{subsidyRefundSummary}</strong></div>
   <SubsidyPayablesPending key={`advance:${initialCase}:${subsidyPlanVersion}`} caseNo={initialCase} version={subsidyPlanVersion} scheme="advance"/>
   {selected === 'advance' && <SubsidyEstimateCard amountNtd={estimatedSubsidyNtd} estimate={subsidyEstimate}/>}
 </>}
 {subsidyRefundItems.length > 0 && <div className="finance-refund-summary-bar"><span>補助退款待結：<strong>{subsidyRefundSummary}</strong></span></div>}
 {generalRefundItems.length > 0 && <section aria-label="一般退款">
   <div className="finance-refund-summary-bar">
    {generalRefundItems.length > 0 && <span>一般退款待結：<strong>{generalRefundSummary}</strong></span>}
   </div>
   <div className="finance-table-container" tabIndex={0} role="region" aria-label="一般退款明細，可左右捲動">
    <table className="finance-table finance-case-periods">
      <thead><tr><th>項目</th><th>預計退款日</th><th>應退</th><th>已退／待退</th><th>出款紀錄</th><th>核銷狀態</th><th>操作</th></tr></thead>
      <tbody>{renderRefundRows(generalRefundItems)}</tbody>
    </table>
   </div>
 </section>}
 {showRefundAccountRow && <p>退款帳戶備查：{refundBankCode ? formatBankDisplay(refundBankCode) : '未填銀行'} {refundAccountNo && '(' + refundAccountNo + ')'}</p>}
 </div></details>
 <details className="finance-case-block" aria-label="補助方案" open>
  <summary>02　補助方案</summary>
  <div className="finance-case-block-body">
    <div className="finance-compact-plan">
      <div className="finance-plan-summary-line">
        <small>本案補助 {data.subsidy_ntd == null ? '金額待確認' : money(data.subsidy_ntd)}</small>
        <strong>{noSubsidy ? noSubsidyLabel : schemeLabel}</strong>
        {selected && <p className="finance-plan-target">{data.full_subsidy && selected === 'direct' ? fullSubsidyDirectTarget : subsidyPlanTargets[selected]}</p>}
        {data.scheme_pending_reason && <FeedbackBanner variant="warning" role="status">{formatAccountingReasonForUser(data.scheme_pending_reason)}</FeedbackBanner>}
        {data.scheme_conflict && !data.scheme_pending_reason && <FeedbackBanner variant="warning" role="status">補助安排與收款來源衝突，待核對</FeedbackBanner>}
        {data.subsidy_pending_reason && <FeedbackBanner variant="warning" role={null}>{formatAccountingReasonForUser(data.subsidy_pending_reason)}</FeedbackBanner>}
        {unpaidRefundAmount != null && <FeedbackBanner variant="warning" role="status">未出款補助退款 {money(unpaidRefundAmount)} 與最新補助 {money(data.subsidy_ntd)} 不同，請開啟補助方案預檢並確認是否更新。</FeedbackBanner>}
      </div>
      {!noSubsidy && <div className="finance-plan-summary-actions">
      {onOpenGovernmentList && <button type="button" className="finance-btn-link" disabled={accountingBusy}
        onClick={onOpenGovernmentList}>前往政府補助清單 →</button>}
      <button type="button" className="finance-btn-primary" disabled={!data.subsidy_plan || !!state.loading}
        onClick={() => open('plan')}>
        {planConfirmed ? '修改補助方案' : '設定補助方案'}
      </button>
      </div>}
    </div>
    {showUnassignedSubsidyEstimate && <div aria-label="政府補助款預估">
      <strong>政府補助款預估 {money(data.subsidy_ntd)}</strong><small>補助歸屬待確認</small>
      <small>{!orderStatus?.includes('取消') && data.estimated_subsidy_payment_date
        ? `預估 ${data.estimated_subsidy_payment_date}` : '日期待確認'}</small>
    </div>}
    {data.full_subsidy && !data.scheme_conflict && !data.historical_stages && <p>全額補助，三期免繳</p>}
    {(schemeSource || (selected && !!data.scheme_evidence_identities?.length)) && <details>
      <summary>查看正式確認來源</summary>
      {schemeSource && <p>{schemeSource}</p>}
      {!!data.scheme_evidence_identities?.length && <ul>{data.scheme_evidence_identities.map(identity => {
        const bankFact = data.bank_facts?.find(row => row.identity === identity);
        const receiptPrefix = identity.startsWith('client:') ? `client-entry:${identity.slice('client:'.length)}:` : null;
        const receipt = data.transactions.find(row => row.identity === identity
          || (receiptPrefix !== null && row.identity.startsWith(receiptPrefix)));
        return <li key={identity}>{bankFact
          ? <>銀行紀錄 · {bankFact.occurred_on} · {money(bankFact.amount_ntd)}</>
          : receipt ? <>客戶入款 · {receipt.occurred_on}</> : '已保存確認依據，原紀錄請至帳務明細查看'}</li>;
      })}</ul>}
    </details>}
    <FinanceCaseBankMemos notes={data.bank_memos ?? []}/>
  </div>
 </details>
 {data.unallocated_service_difference_ntd != null && <p className="finance-unallocated-service-difference">待人工對帳服務費差額 {money(data.unallocated_service_difference_ntd)}，負擔歸屬待確認。</p>}
 <details className="finance-case-block" aria-label="月嫂薪資" open><summary>03　月嫂薪資</summary><div className="finance-case-block-body">
  {ongoingReasons.filter(isStaffSettlementReason).map(reason=><FeedbackBanner key={reason} variant="warning" role="status">{formatAccountingReasonForUser(reason)}</FeedbackBanner>)}
  {payrollNeedsReview && <section aria-label="月嫂薪資待核對">
    <p>{payrollMembersPending ? (staffItems.length
      ? '部分月嫂尚未建立正式應付，請核對排班與薪資來源。'
      : '月嫂尚未建立正式應付，請核對排班與薪資來源。')
      : payrollMismatch ? '正式排班與目前月嫂應付有差額，請先預覽最新計算。'
      : '月嫂應付來源待核對，請先確認個別月嫂的服務量、計薪費率或付款來源。'}</p>
    {payrollHistoricalUnconfirmed && <p>{payrollHistoricalFrozen
      ? '本案月嫂明細已核銷或經人工鎖定，請另行核對差額，不可在此覆寫。'
      : '請先核對正式歷史服務歸屬與原應付來源；來源未確認，不可在此更正。'}</p>}
    <button type="button" className="finance-btn-secondary"
      disabled={payrollHistoricalUnconfirmed||accountingBusy||accountingDraft||state.loading===true||pendingAccountingRefresh}
      onClick={()=>setPayrollPreviewRequest(old=>({caseNo:initialCase,sequence:(old?.sequence??0)+1}))}>
      前往帳務更正預覽
    </button>
  </section>}
  {staffAvailability.length>0&&<section aria-label={payrollCaseHistorical?'歷史月嫂應付依據':'月嫂應付依據'}>
    {staffAvailability.map((item,index)=><div key={`${item.assignment_id??'unknown'}:${item.staff_id??'unknown'}:${index}`}>
      <strong>{staffLabel(item) || '月嫂歸屬待確認'}</strong>
      {item.status!=='formal' && <span className="finance-tag-warn">{item.status==='not_established'?'尚未建帳':'應付來源待核對'}</span>}
      {item.status==='not_established'&&item.estimated_amount_ntd!=null&&<p>薪資試算 {money(item.estimated_amount_ntd)}，尚未建帳。</p>}
      {item.status!=='formal' && [...new Set(item.pending_reasons.map(reason=>formatAccountingReasonForUser(reason)))].map(reason=><p key={reason}>{reason}</p>)}
      {item.estimated_self_pay_date&&<p>自備款預計付款日 {item.estimated_self_pay_date}</p>}
      {item.estimated_subsidy_date&&<p>補助款預計付款日 {item.estimated_subsidy_date}</p>}
      {item.recorded_due_date&&<p>原已保存付款日 {item.recorded_due_date}</p>}
    </div>)}
  </section>}

  <div className="finance-staff-summary-cards" aria-label="月嫂薪資匯總">
    <div className="finance-staff-summary-card">
      <small>{staffItems.length
        ? payrollNeedsReview ? '已建立應付合計' : '應付月嫂總額'
        : '月嫂薪資金額'}</small>
      <strong>{staffItems.length ? money(staffPayableTotal) : staffEstimate != null ? money(staffEstimate) : '待確認'}</strong>
      {!staffItems.length && !isEstablishedUnserved && <small>{staffEstimate != null ? '薪資試算，尚未建帳' : '尚未建帳'}</small>}
    </div>
    <div className="finance-staff-summary-card">
      <small>已核銷金額（含內扣手續費）</small>
      <strong>{staffItems.length || isEstablishedUnserved ? money(staffPaidTotal) : '—'}</strong>
    </div>
    <div className="finance-staff-summary-card">
      <small>尚待出款</small>
      <strong className={staffItems.length > 0 && staffRemainingTotal === 0 ? 'finance-paid' : ''}>
        {staffItems.length === 0 ? (isEstablishedUnserved ? money(0) : '—') : staffRemainingTotal === 0 ? (staffItems.some(item => (item.root_settled_ntd ?? 0) > 0) ? 'Root 已結清' : staffPaidTotal > 0 ? '已付齊' : '已結清') : money(staffRemainingTotal)}
      </strong>
    </div>
  </div>

  {selected === 'direct' && <p className="finance-direct-payroll-note">{data.full_subsidy ? '政府直撥月嫂' : '政府直退／工會不經手'}。本案補助由政府直接給付，不經工會退款核銷。下列僅列工會經手的月嫂薪資。</p>}
  {selected === 'split' && staffSubsidyPortions.length === 0 && <section aria-label="補助款轉付月嫂">
    <SubsidyEstimateCard amountNtd={estimatedSubsidyNtd} estimate={subsidyEstimate}/>
    <p>尚無正式補助分期明細</p>
    {actionHints?.subsidy_installments_missing &&
      <SubsidyPayablesPending key={`split:${initialCase}:${subsidyPlanVersion}`} caseNo={initialCase} version={subsidyPlanVersion} scheme="split"/>}
  </section>}

  {staffItems.length > 0 ? (
    <div className="finance-table-container" tabIndex={0} role="region" aria-label="月嫂薪資與核銷明細">
      <table className="finance-table finance-case-periods finance-payroll-table">
        <thead>
          <tr><th>款項段</th><th>預計撥款日</th><th>應付</th><th>已核銷／待付</th><th>出款紀錄</th><th>狀態</th></tr>
        </thead>
        {[...staffPayrollGroups].map(([key, items]) => {
          const [first] = items;
          const serviceDays = first.service_days ?? availabilityByObligation.get(first.identity)?.service_days;
          const hostsSubsidy = staffPayrollGroups.size > 1 && staffSubsidyPortions.length === 1
            && items.some(item => item.identity === staffSubsidyPortions[0].item.identity)
            && staffSubsidyPortions[0].portion.amount_ntd > 0;
          return <tbody key={key}>
            <tr className="finance-payroll-owner"><th colSpan={6} scope="rowgroup">
              {staffLabel(first) || '月嫂歸屬待確認'}
              {serviceDays != null && <small>服務 {serviceDays} 天</small>}
              {hostsSubsidy && <small className="finance-tag-imported">{serviceDays == null ? '承接本案補助' : '服務最多・承接本案補助'}</small>}
            </th></tr>
            {items.flatMap(item => {
              const transactions = staffTransactions.filter(row => row.item_identity === item.identity);
              const portions = item.funding_portions?.filter(portion => portion.amount_ntd > 0) ?? [];
              const availability = availabilityByObligation.get(item.identity);
              return (portions.length ? portions : [null]).map((portion, position) => {
                const due = portion ? portion.due_date : item.due_date;
                const amount = portion ? portion.amount_ntd : item.expected_ntd;
                const paid = portion ? portion.settled_ntd : item.actual_ntd;
                const left = portion ? portion.remaining_ntd : item.remaining_ntd;
                const portionDisplay = portion ? fundingPortionPresentation(portion) : null;
                const settled = left === 0 || Boolean(item.settled) || item.remaining_ntd === 0;
                const noPaymentNeeded = amount === 0 && !transactions.length;
                const rootSettled = (item.root_settled_ntd ?? 0) > 0;
                const records = transactions.filter(transaction => {
                  const fundingKnown = portions.some(value => value.funding_kind === transaction.funding_kind);
                  return fundingKnown ? transaction.funding_kind === portion?.funding_kind : position === 0;
                });
                const needsArrangement = !due || availability?.pending_reasons.some(reason => [
                  'historical_payroll_due_date_missing', 'historical_payroll_funding_source_missing',
                  'historical_payroll_end_date_missing', 'historical_payroll_installment_date_pending',
                  'historical_payroll_funding_pending', 'historical_payroll_funding_conflict',
                ].includes(reason));
                const state = portionDisplay?.reviewStatus ?? (noPaymentNeeded ? '無需出款' : settled ? (rootSettled ? 'Root 已結清（非銀行核銷）' : !portion && transactions.some(tx => (tx.transfer_fee_ntd ?? 0) > 0) ? '手續費內扣結清' : '已結清')
                  : needsArrangement ? '付款安排待確認' : due < today ? '已屆撥款日・待出款'
                  : due === today ? '今日到期・待出款' : (paid ?? 0) > 0 ? '部分出款' : '待出款');
                return (
                  <tr key={`${item.identity}:${portion?.funding_kind ?? 'total'}`}>
                    <td><strong>{portion ? (portion.funding_kind === 'client' ? '自備款' : '補助款') : '月嫂服務費'}</strong>
                      {portion && <small className="finance-tag-imported">{portion.funding_kind === 'client' ? '永豐' : '台新'}</small>}
                      {!portion && selected === 'split' && <small>分期來源待確認</small>}</td>
                    <td>{due ?? '日期待確認'}</td>
                    <td>{money(amount)}</td>
                    <td><span>已核銷 {portionDisplay?.settledAmount ?? money(paid)}</span>{(!settled || portionDisplay?.reviewStatus) && <small>待付 {portionDisplay?.remainingAmount ?? money(left)}</small>}</td>
                    <td>
                      {records.length ? records.map(transaction => {
                        const sharedRecord = transaction.payout_event_identity != null
                          && firstPayoutRecordByEvent.get(transaction.payout_event_identity) !== transaction.identity;
                        const unassigned = portions.length > 1
                          && !portions.some(value => value.funding_kind === transaction.funding_kind);
                        return <div key={transaction.identity} className="finance-payroll-transfer">
                          <span>{transaction.occurred_on} · {receiptSource(transaction.bank)}
                            {!sharedRecord && transaction.bank_amount_ntd != null && <> · 銀行實付 {money(transaction.bank_amount_ntd)}</>}</span>
                          {!sharedRecord && transaction.transfer_fee_ntd != null && transaction.transfer_fee_ntd > 0 && <small>內扣手續費 {money(transaction.transfer_fee_ntd)}</small>}
                          {transaction.combined_payout && <small className="finance-tag-imported">合併匯款</small>}
                          {sharedRecord && <small>本款項核銷 {money(transaction.amount_ntd)}</small>}
                          {unassigned && <small>整筆應付的出款紀錄，未按款項段分配</small>}
                        </div>;
                      }) : noPaymentNeeded ? '無需出款' : transactions.length && portions.length > 1
                        && transactions.some(value => !value.funding_kind) ? '另有未分段出款紀錄' : '尚無已核銷出款'}
                    </td>
                    <td className={settled ? 'finance-paid' : due && due < today ? 'finance-diff-under' : ''}>{state}</td>
                  </tr>
                );
              });
            })}
          </tbody>;
        })}
      </table>
    </div>
  ) : <div role="region" aria-label="月嫂薪資與核銷明細"><p className="finance-empty-payroll-container">尚未建立月嫂應付明細。原因、預計撥款日、已核銷與待出款金額待確認。</p></div>}
  {recoveries?.case_no===initialCase?recoveries.items.filter(item=>item.remaining_ntd>0).map(recovery=>{
    const located=recovery.has_source_cash_evidence&&recovery.source_obligation_identities?.some(identity=>staffItems.some(item=>item.identity===identity));
    return <div key={recovery.identity}><span>{staffLabel(recovery)} · 正式未解除追償 {money(recovery.remaining_ntd)}</span>{located?<button type="button" className="finance-btn-secondary" onClick={()=>setRecoveryTarget({staffId:recovery.staff_id,identity:recovery.identity})}>核對追償</button>:<span>差額待查</span>}</div>;
  }):recoveryError?<p role="alert">{recoveryError}</p>:null}
  {recoveryTarget&&<StaffOverpaymentRecoveryActions key={`${recoveryTarget.staffId}:${recoveryTarget.identity}`} staffId={recoveryTarget.staffId} recoveryIdentity={recoveryTarget.identity} onCommitted={refreshAfterAccountingChange}/>}
 </div></details>


 </div>{view==='plan'&&!noSubsidy&&data.subsidy_plan&&<FinanceSubsidyPlanForm key={initialCase} caseNo={initialCase} source={data.subsidy_plan} subsidyAmount={data.subsidy_ntd} bankMemos={data.bank_memos??[]} arrangement={data.arrangement} reconfirmationRequired={reconfirmationRequired} unpaidRefundChanged={unpaidRefundAmount != null} confirmationEvidenceChanged={confirmationEvidenceChanged} fullSubsidy={fullSubsidy} onBack={back} onSaved={()=>{setView(null);refreshAfterAccountingChange();}}/>}
 </>}
 </section>;
}
export function FinanceAccountingWarnings({ onCase }: { onCase: (caseNo: string) => void }) {
  const [data, setData] = useState<CaseAccounting[] | null>(null);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => { const controller = new AbortController(); setData(null); setError(''); void financeAccountingClient.warnings(controller.signal).then(value => { if (!controller.signal.aborted) setData(value); }).catch(error => { if (!controller.signal.aborted) setError(formatAccountingQueryError(error,'帳務警示暫時無法取得，請重新整理。')); }); return () => controller.abort(); }, [revision]);
  return <section><h2>共用帳務警示</h2>{error ? <p role="alert">{error}</p> : !data ? <p role="status">正在載入帳務警示…</p> : !data.length ? <p className="finance-state">目前沒有帳務警示。</p> : data.map(row => <div key={row.case_no}><button className="finance-btn-secondary" type="button" onClick={() => onCase(row.case_no)}>{row.case_no} · {row.client_name} · 查看案件</button><AccountingWarningList data={row} onChange={() => setRevision(value => value + 1)} /></div>)}</section>;
}
