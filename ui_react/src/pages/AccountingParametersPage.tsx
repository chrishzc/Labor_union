import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useEffect, useState } from 'react';
import { accountingPricingClient, defaultDailySubsidyHours, policyDepositDays, PricingPolicySchema, pricingTermsError, pricingIdentityLabel, pricingPolicyDraft, type PricingCatalog, type PricingPolicy, type PricingPolicyIdentity } from '../api/client_finance/accounting_pricing_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { useUnsavedChanges, useUnsavedNavigation } from '../components/UnsavedChanges';
import './AccountingParametersPage.css';

const today = () => new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Taipei' }).format(new Date());
const identity = (identity_name: string, rule: PricingPolicyIdentity['rule'], subsidy_hours: number, daily_subsidy_hours: number, rate: number): PricingPolicyIdentity =>
  ({ identity_name, rule, subsidy_hours, daily_subsidy_hours, client: { covered: rule === 'non_citizen' ? 0 : rate, excess: rate }, payroll: { covered: rule === 'non_citizen' ? 0 : rate, excess: rate } });
export function initialPricingPolicy(): PricingPolicy {
  return pricingPolicyDraft({ effective_on: today(), identities: [identity('一般市民', 'citizen', 40, 4, 300), identity('補助市民', 'social', 120, 8, 350), identity('非市民', 'non_citizen', 0, 0, 320)],
    twins_client: { covered: 450, excess: 450 }, twins_payroll: { covered: 450, excess: 450 } });
}
const copy = <T,>(value: T): T => structuredClone(value);
// The same fallback used by case bootstrap when the policy has no explicit deposit days.
const defaultDepositDays = { citizen: 5, social: 0, non_citizen: 5 };
type Pending = { policy: PricingPolicy; revision: number; reason: string; key: string };

function policySaveError(error: ApiHttpError): string {
  if (error.status === 409) return '政策已被其他人更新，請重新載入後核對草稿。';
  if (error.status === 401 || error.status === 403) return `權限不足（${error.status}）：目前帳號僅可檢視，請聯絡工會管理員。`;
  if (error.status === 400 || error.status === 422) {
    const typed = error.typedError;
    const detail = typeof error.raw === 'object' && error.raw !== null && 'detail' in error.raw ? error.raw.detail : undefined;
    // Only display the intended message/field descriptions, never raw validation input or context.
    const messages = typed
      ? [typed.message, ...typed.field_errors.map(({ field, message }) => `${field}：${message}`)]
      : typeof detail === 'string' ? [detail]
      : Array.isArray(detail) ? detail.flatMap(item => item && typeof item === 'object' && typeof item.msg === 'string' ? [item.msg] : [])
      : [];
    return `欄位錯誤（${error.status}）：${messages.filter(Boolean).join('；') || '請確認欄位格式與數值。'}`;
  }
  return '儲存未完成，請確認欄位與權限。';
}

export function AccountingParametersPage() {
  const [catalog, setCatalog] = useState<PricingCatalog | null>(null);
  const [draft, setDraft] = useState<PricingPolicy>(initialPricingPolicy);
  const [baseline, setBaseline] = useState<PricingPolicy>(initialPricingPolicy);
  const [reason, setReason] = useState('');
  const [tab, setTab] = useState<'pricing' | 'history'>('pricing');
  const [viewVersion, setViewVersion] = useState<number | null>(null);
  const [status, setStatus] = useState<'loading' | 'ready' | 'saving' | 'unknown' | 'error'>('loading');
  const [message, setMessage] = useState('');
  const [validationAttempted, setValidationAttempted] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const { requestLeave } = useUnsavedNavigation();
  const dirty = JSON.stringify(draft) !== JSON.stringify(baseline) || reason !== '';
  const busy = status === 'saving' || status === 'unknown';
  const subsidyError = draft.identities.map(item => {
    const error = pricingTermsError(item);
    return error && item.rule !== 'non_citizen' && item.client.covered !== item.payroll.covered
      ? `${item.identity_name}：補助內時薪必須相等（${item.client.covered} ≠ ${item.payroll.covered}）。` : error;
  }).find(Boolean) || (draft.twins_client.covered !== draft.twins_payroll.covered ? `雙胞胎補助內時薪必須相等（${draft.twins_client.covered} ≠ ${draft.twins_payroll.covered}）。` : draft.twins_client.covered <= 0 ? '雙胞胎補助內時薪必須為正整數。' : '');
  const validationError = !pending && (subsidyError || (validationAttempted && !PricingPolicySchema.safeParse(draft).success
    ? '請確認生效日期、補助時數與時薪。用盡後時薪須為正整數，訂金天數須留空或填非負整數。' : ''));
  const unsavedRef = useUnsavedChanges('帳務參數設定', dirty ? [{ label: '計價政策與訂金天數', before: '已載入的參數', after: '有未儲存的政策調整' }] : [], {
    busy, save: () => save(), discard: () => { setDraft(copy(baseline)); setReason(''); setValidationAttempted(false); setMessage(''); },
  });

  useEffect(() => {
    let active = true;
    accountingPricingClient.catalog().then(value => {
      if (!active) return;
      const policy = pricingPolicyDraft(value.versions[0]?.policy ?? initialPricingPolicy());
      setCatalog(value); setDraft(copy(policy)); setBaseline(copy(policy)); setStatus('ready');
    }).catch(() => { if (active) { setStatus('error'); setMessage('帳務參數讀取失敗，請重新載入。'); } });
    return () => { active = false; };
  }, []);

  const update = (index: number, change: Partial<PricingPolicyIdentity>) => setDraft(current => ({ ...current, identities: current.identities.map((item, i) => i === index ? { ...item, ...change } : item) }));
  const save = async () => {
    if (!catalog || status === 'saving') return;
    const checked = PricingPolicySchema.safeParse(draft);
    if (!pending && (!checked.success || subsidyError)) { setValidationAttempted(true); setMessage(''); return; }
    setValidationAttempted(false);
    const command = pending ?? { policy: copy(draft), revision: catalog.revision, reason: reason.trim(), key: `pricing-policy:${crypto.randomUUID()}` };
    setPending(command); setStatus('saving'); setMessage('');
    let applied = false;
    try {
      const receipt = await accountingPricingClient.savePolicy(command.policy, command.revision, command.reason, command.key);
      applied = true;
      const value = await accountingPricingClient.catalog();
      if (!value.versions.some(item => item.revision === receipt.revision && JSON.stringify(pricingPolicyDraft(item.policy)) === JSON.stringify(command.policy))) throw new Error('readback mismatch');
      setCatalog(value); setBaseline(copy(command.policy)); setDraft(copy(command.policy)); setReason(''); setPending(null); setStatus('ready');
      setMessage(`版本 ${receipt.revision} 已儲存；依生效日期套用新案件。`);
    } catch (error) {
      if (!applied && error instanceof ApiHttpError && error.status < 500) {
        setPending(null); setStatus('error'); setMessage(policySaveError(error));
      } else { setStatus('unknown'); setMessage('儲存結果尚未確認。請按「重試原儲存」確認同一筆修改。'); }
    }
  };
  const historyPolicy = catalog?.versions.find(item => item.revision === viewVersion)?.policy;
  const shown = tab === 'history' ? historyPolicy : draft;
  const renderRows = (policy: PricingPolicy, readOnly: boolean) => <div className="pricing-table-wrap"><table className="pricing-table pricing-identity-table"><thead>
    <tr><th rowSpan={2}>身分</th><th rowSpan={2}>補助上限（小時）</th><th rowSpan={2}>每日最高補助時數上限（小時）</th><th colSpan={2}>客戶收費時薪（元）</th><th colSpan={2}>月嫂薪資時薪（元）</th><th className="pricing-deposit-heading" rowSpan={2}>訂金天數</th></tr>
    <tr><th>補助內</th><th>用盡後</th><th>補助內</th><th>用盡後</th></tr></thead><tbody>{policy.identities.map((item, index) => <tr key={item.identity_name}>
      <th scope="row">{readOnly ? pricingIdentityLabel(item) : item.identity_name}
        {item.rule === 'non_citizen' && '（不適用補助）'}
        {readOnly && pricingIdentityLabel(item) !== item.identity_name && <div className="pricing-note">原版本名稱：{item.identity_name}</div>}
      </th>
      <td><span className="pricing-mobile-label" aria-hidden="true">補助上限（小時）{item.rule === 'non_citizen' && '（不適用補助）'}</span><input title={item.rule === 'non_citizen' ? '不適用補助' : undefined} aria-label={`${item.identity_name} 補助上限`} type="number" min="0" step="0.5" value={item.subsidy_hours} disabled={readOnly || item.rule === 'non_citizen'} onChange={event => update(index, { subsidy_hours: Number(event.target.value) })} /></td>
      <td><span className="pricing-mobile-label" aria-hidden="true">每日最高補助時數上限（小時）{item.rule === 'non_citizen' && '（不適用補助）'}</span><input title={item.rule === 'non_citizen' ? '不適用補助' : undefined} aria-label={`${item.identity_name} 每日最高補助時數上限`} type="number" min="0" max="24" step="0.5" value={item.daily_subsidy_hours ?? defaultDailySubsidyHours(item.identity_name, item.rule)} disabled={readOnly || item.rule === 'non_citizen'} onChange={event => update(index, { daily_subsidy_hours: Number(event.target.value) })} /></td>
      {(['client', 'payroll'] as const).flatMap(owner => (['covered', 'excess'] as const).map(tier => {
        const label = `${owner === 'client' ? '客戶' : '月嫂'}${tier === 'covered' ? '補助內' : '用盡後'}時薪`;
        return <td key={`${owner}-${tier}`}><span className="pricing-mobile-label" aria-hidden="true">{label}{item.rule === 'non_citizen' && tier === 'covered' && '（不適用補助）'}</span><input title={item.rule === 'non_citizen' && tier === 'covered' ? '不適用補助' : undefined} aria-label={`${item.identity_name} ${label}`} type="number" min={tier === 'covered' && item.subsidy_hours === 0 ? 0 : 1} step="1" value={item[owner][tier]} disabled={readOnly || (item.rule === 'non_citizen' && tier === 'covered')} onChange={event => update(index, { [owner]: { ...item[owner], [tier]: Number(event.target.value) } })} /></td>;
      }))}
      <td><span className="pricing-mobile-label" aria-hidden="true">訂金天數</span><input className="pricing-deposit-input" aria-label={`${item.identity_name} 訂金天數`} aria-describedby="pricing-deposit-help"
        type="number" min="0" max="2147483647" step="1"
        value={policyDepositDays(policy, item) ?? (readOnly ? defaultDepositDays[item.rule] : '')}
        placeholder={String(defaultDepositDays[item.rule])}
        disabled={readOnly} onChange={event => update(index, { deposit_service_days: event.target.value === '' ? null : event.target.valueAsNumber })} /></td>
    </tr>)}</tbody></table></div>;
  return <div ref={unsavedRef}>
  <ManagementPageHeader title="帳務參數設定" description="新增政策版本；既有案件維持原設定。">
    <button className="pricing-reload" disabled={busy} onClick={() => requestLeave(() => window.location.reload())}>重新載入</button>
  </ManagementPageHeader>
  <div className="pricing-page">
    <nav className="pricing-tabs" aria-label="帳務參數分頁" role="tablist">{(['pricing', 'history'] as const).map(value => <button key={value} role="tab" aria-selected={tab === value} disabled={busy} onClick={() => setTab(value)}>{value === 'pricing' ? '計價與補助' : '版本紀錄'}</button>)}</nav>
    <div className="pricing-notice">新案件自生效日 00:00 起適用（台灣時間）。既有案件沿用原版本。</div>
    {tab === 'pricing' && catalog?.versions[0]?.policy.identities.some(item => pricingIdentityLabel(item) !== item.identity_name) &&
      <p className="pricing-notice">已依一般市民／補助市民名稱建立新稿，原時數與費率保留。請儲存新版本供新案件使用；既有版本與案件設定維持原紀錄。</p>}
    {message && <p className="pricing-status" role={status === 'error' || status === 'unknown' ? 'alert' : 'status'}>{message}</p>}
    {status === 'loading' && <p role="status">正在讀取政策版本…</p>}
    {tab === 'history' && catalog && <section className="pricing-section"><h2>版本紀錄</h2>{catalog.versions.length === 0 ? <p>尚未建立政策版本。</p> : <div className="pricing-table-wrap pricing-history-wrap" tabIndex={0} role="region" aria-label="版本紀錄表格"><table className="pricing-table"><thead><tr><th>版本</th><th>生效日期</th><th>操作人</th><th>變更說明</th></tr></thead><tbody>{catalog.versions.map(item => <tr className="pricing-history-row" key={item.revision}><td><button onClick={() => setViewVersion(item.revision)}>版本 {item.revision}</button></td><td>{item.policy.effective_on}</td><td>{item.actor}</td><td>{item.reason}</td></tr>)}</tbody></table></div>}</section>}
    {shown && catalog && <><label className="pricing-field">生效日期<input type="date" required value={shown.effective_on} disabled={busy || status === 'loading' || tab === 'history'} onChange={event => setDraft(current => ({ ...current, effective_on: event.target.value }))} /></label>
      <section className="pricing-section"><div className="pricing-section-heading"><h2>補助身分與分段時薪</h2></div>{renderRows(shown, busy || status === 'loading' || tab === 'history')}
        <p className="pricing-note">補助範圍內客戶與月嫂時薪須相等，用盡後可分別調整。非市民補助時數與補助內時薪均為 0，自費時薪維持用盡後設定。</p>
        <p id="pricing-deposit-help" className="pricing-note">留空顯示預設天數。填 0 免收訂金服務費。全額補助且免自備時，各期免繳。</p>
        <p className="pricing-note">請到「帳務中心」開啟案件明細，設定補助款歸屬。</p>
      </section>
      <section className="pricing-section"><h2>雙胞胎費率</h2><div className="pricing-table-wrap"><table className="pricing-table"><thead><tr><th>客戶補助內時薪</th><th>客戶用盡後時薪</th><th>月嫂補助內時薪</th><th>月嫂用盡後時薪</th></tr></thead><tbody><tr>{(['twins_client', 'twins_payroll'] as const).flatMap(owner => (['covered', 'excess'] as const).map(tier => <td key={`${owner}-${tier}`}><input aria-label={`雙胞胎${owner === 'twins_client' ? '客戶' : '月嫂'}${tier === 'covered' ? '補助內' : '用盡後'}時薪`} type="number" min="1" step="1" value={shown[owner][tier]} disabled={busy || status === 'loading' || tab === 'history'} onChange={event => setDraft(current => ({ ...current, [owner]: { ...current[owner], [tier]: Number(event.target.value) } }))} /></td>))}</tr></tbody></table></div><p className="pricing-note">單胞胎依身分設定；雙胞胎優先套用此處費率，補助上限仍依身分。</p></section>
      {tab === 'pricing' && <><section className="pricing-section"><label className="pricing-field">變更說明（選填）<textarea maxLength={500} value={reason} disabled={busy || status === 'loading'} onChange={event => setReason(event.target.value)} /></label></section><div className="pricing-actions"><button disabled={busy} onClick={() => requestLeave(() => undefined)}>取消修改</button>{validationError && <span id="pricing-validation-reason" role="alert" className="inline-reason is-error">{validationError}</span>}<button aria-describedby={validationError ? "pricing-validation-reason" : undefined} className="pricing-primary" disabled={status === 'saving' || (!pending && !!subsidyError)} onClick={() => void save()}>{status === 'saving' ? '儲存中…' : pending ? '重試原儲存' : '儲存新版本'}</button></div></>}
    </>}
  </div></div>;
}
