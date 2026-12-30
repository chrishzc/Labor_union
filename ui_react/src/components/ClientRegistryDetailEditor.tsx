import { matchingPlanSyncResultText, matchingPlanSyncNextStep, type MatchingPlanSync } from '../api/orders/matching_plan_sync_schemas';
import { useUnsavedChanges } from './UnsavedChanges';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { clientRegistryClient } from '../api/client_registry/client_registry_client';
import type { BeClassChanges, ClientProfileChanges, ClientRegistryChangeHistoryItem, ClientRegistryDetail, RegistryMutationPreview } from '../api/client_registry/client_registry_schemas';
import { ApiHttpError } from '../api/shared/typed_errors';
import { OrderTermsMutationPanel } from './OrderTermsMutationPanel';
import { OrderIntakeRepairPanel } from './OrderIntakeRepairPanel';
import { OrderTermsUnavailableNote } from './OrderTermsUnavailableNote';
import { CaseArchitectureBootstrapRepairPanel } from './CaseArchitectureBootstrapRepairPanel';
import { ClientRegistryServiceStaff } from './ClientRegistryServiceStaff';
import { ClientRegistryVirtualAccount } from './ClientRegistryVirtualAccount';
import { ClientRegistryAccountingSummary } from './ClientRegistryAccountingSummary';
import { CasePricingAdjustmentPanel } from './CasePricingAdjustmentPanel';
import { HistoricalAccountingPending, HistoricalCorrectionAccounting } from './HistoricalCorrectionAccounting';
import { useAdminOperationsViews } from '../pages/admin_operations_view_cache';
import { FeedbackBanner, type FeedbackBannerVariant } from './ui/FeedbackBanner';
import '../pages/ClientRegistryPage.css';

const profileLabels: Record<string, string> = { identity_status: '補助身分', name: '姓名', gender: '性別', phone: '電話（手機／市話）', email: 'Email', city: '縣市', district: '區域', address: '地址', due_month: '預產期／預計服務開始月份', reject_reason: '不符合原因', residence_type: '住宅型態', delivery_type: '生產方式', notes: '客戶備註（主檔）', admin_notes: '行政註記（客戶主檔）', service_type: '服務方式（排班參考）' };
const beclassLabels: Record<string, string> = { requires_cooking: '下廚料理需求', birth_date: '產婦生日', refund_bank_code: '退款銀行及分行代碼（7碼）', refund_account_no: '退款帳號（文字，保留前導零）', tel: '市話', ext: '分機', zip_code: '郵遞區號', admin_notes: '報名註記', multi_birth_count: '胎數（單胞胎／雙胞胎）', birth_order: '第幾胎', holiday_double_pay: '三節假日雙薪意願', ingredient_purchase: '代購食材' };
const birthOrderOptions = Array.from({ length: 9 }, (_, index) => String(index + 1));
const identityLabels: Record<string, string> = { id_number: '身分證字號' };
const careLabels: Record<string, string> = {
  dietary_habits: '飲食習慣與中藥接受度', vegetarian_preference: '可否接受蛋奶素餐食', alcohol_ratio: '餐飲含酒比例',
  cooking_oil_type: '料理用油', maternal_allergy: '過敏體質', special_care_notes: '特殊照護注意事項',
  meal_preferences: '餐點喜忌', cooking_tools: '現有烹煮工具', bath_water_prep: '洗澡水準備', breastfeeding_method: '哺乳方式',
  stair_floor_fee_mode: '服務樓層方式', parking_space_provided: '停車位', other_babies_present: '服務時間內的其他寶寶',
};
const financeLabels: Record<string, string> = {
  virtual_account: '本案專屬虛擬帳號', service_unit_price_ntd: '服務單價', service_hours: '服務總時數',
  customer_payable_total_ntd: '客戶應付總額', deposit_amount_ntd: '定金金額', first_payment_amount_ntd: '第一期金額',
  second_payment_amount_ntd: '第二期金額', received_total_ntd: '已入帳金額', customer_balance_ntd: '客戶待繳／應退差額',
  subsidy_amount_ntd: '本案補助金額', subsidy_return_amount_ntd: '客戶補助待退金額', subsidy_return_due_date: '補助退款日期', subsidy_return_status: '補助退款狀態',
};
type Section = 'profile' | 'identity' | 'beclass' | 'care';
const sections: readonly Section[] = ['profile', 'identity', 'beclass', 'care'];
type Scalar = string | boolean | number | null;
type Draft = Record<string, Scalar>;
type RefundField = 'refund_bank_code' | 'refund_account_no';
const canConfirmRefundBlank = (detail: ClientRegistryDetail, field: RefundField, value: Scalar | undefined) =>
  detail.beclass.status === 'ready' && detail.beclass.source_kind === 'imported' &&
  detail.beclass.field_capabilities[field]?.editable === true && (value === '' || value == null) &&
  (detail.import_field_issues ?? []).some(issue => issue.owner === 'client_beclass' && issue.source === 'client_beclass' && issue.field === field);
type Action = { preview: RegistryMutationPreview | null; changes: Draft; message: string; messageTone: FeedbackBannerVariant; loading: boolean; key: string | null; applied: boolean; unknown: boolean; accountingPending: readonly string[]; matchingPlanSynces?: ReadonlyArray<MatchingPlanSync & {case_no:string}> };
const idle = (): Action => ({ preview: null, changes: {}, message: '', messageTone: 'status', loading: false, key: null, applied: false, unknown: false, accountingPending: [] });
const labels = { profile: profileLabels, identity: identityLabels, beclass: beclassLabels, care: careLabels };
const title = { profile: '客戶主檔', identity: '身分證字號', beclass: '報名問卷資料（BeClass）', care: 'BeClass 照護與特殊計費' };
const owner = (section: Section) => section === 'profile' ? 'profile' : 'beclass';
const sharedProfileFields = ['name', 'email', 'phone', 'city', 'address'] satisfies (keyof ClientRegistryDetail['client']['values'])[];
const source = (detail: ClientRegistryDetail, section: Section): Draft => {
  if (section === 'identity') return { id_number: detail.beclass.values?.id_number ?? null };
  if (section !== 'profile') return section === 'beclass' ? detail.beclass.values ?? {} : detail.order_information.values ?? {};
  const values = { ...detail.client.values };
  if (detail.beclass.status === 'ready') {
    for (const field of sharedProfileFields) {
      const fallback = detail.beclass.values?.[field];
      if (!values[field]?.trim() && fallback?.trim()) values[field] = fallback;
    }
  }
  return values;
};
const display = (value: Scalar | undefined) => value === null || value === undefined || value === '' ? '未登錄' : typeof value === 'boolean' ? value ? '是' : '否' : String(value);
const diff = (draft: Draft, values: Draft, section: Section): Draft => Object.fromEntries(Object.keys(labels[section])
  .filter((field) => (draft[field] === '' ? null : draft[field] ?? null) !== (values[field] === '' ? null : values[field] ?? null))
  .map((field) => [field, draft[field] === '' ? null : draft[field] ?? null]));
const errorText = (error: unknown) => error instanceof ApiHttpError ? `${error.message}（${error.code}）` : error instanceof Error ? error.message : '操作失敗，請重新確認。';

const ClientChangeHistory: React.FC<{ detail: ClientRegistryDetail }> = ({ detail }) => {
  const [items, setItems] = useState<ClientRegistryChangeHistoryItem[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [expanded, setExpanded] = useState(false);
  useEffect(() => {
    let active = true;
    setItems(null); setLoading(true); setError('');
    void clientRegistryClient.history(detail.case_no).then((history) => {
      if (active) setItems(history);
    }).catch((caught) => {
      if (active) setError(errorText(caught));
    }).finally(() => {
      if (active) setLoading(false);
    });
    return () => { active = false; };
  }, [detail, retry]);
  return <section className="registry-editor registry-history-panel" aria-label="變更歷程">
    <details onToggle={(event) => setExpanded(event.currentTarget.open)}>
      <summary className="registry-history-toggle" tabIndex={0}><h3>變更歷程<small>{loading ? '載入中' : error ? '讀取失敗' : `共 ${items?.length ?? 0} 筆`}</small></h3></summary>
      <div className="registry-history-scroll" role="region" aria-label="變更歷程紀錄" tabIndex={expanded ? 0 : -1}>
    {loading && <p role="status">正在載入變更歷程…</p>}
    {error && <div role="alert"><p>變更歷程讀取失敗：{error}</p><button type="button" disabled={!expanded} onClick={() => setRetry((value) => value + 1)}>重新讀取變更歷程</button></div>}
    {!loading && !error && items?.length === 0 && <p role="status">此案件目前沒有已記錄的變更原因。</p>}
    {items && items.length > 0 && <ol className="registry-history">{items.map((item) => <li key={`${item.event_type}-${item.sequence}`}>
      <div><strong>{item.sequence}. {item.label}</strong><time dateTime={item.occurred_at}>{new Intl.DateTimeFormat('zh-TW', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Taipei' }).format(new Date(item.occurred_at))}</time></div>
      <p>{item.reason}</p><small>操作人員：{item.actor}</small>
    </li>)}</ol>}
      </div>
    </details>
  </section>;
};

export interface RegistryEditState { dirty: boolean; busy: boolean }
interface Props {
  detail: ClientRegistryDetail;
  focusField?: string;
  onRefresh: () => Promise<ClientRegistryDetail>;
  onStateChange: (state: RegistryEditState) => void;
  onOpenServiceArrangement?: (recalculateDates: boolean) => void;
}

export const ClientRegistryDetailEditor: React.FC<Props> = ({ detail, focusField = '', onRefresh, onStateChange, onOpenServiceArrangement }) => {
  const views = useAdminOperationsViews();
  const [drafts, setDrafts] = useState<Record<Section, Draft>>(() => ({ profile: { ...source(detail, 'profile') }, identity: { ...source(detail, 'identity') }, beclass: { ...source(detail, 'beclass') }, care: { ...source(detail, 'care') } }));
  const [actions, setActions] = useState<Record<Section, Action>>({ profile: idle(), identity: idle(), beclass: idle(), care: idle() });
  const [confirmedBlankRefunds, setConfirmedBlankRefunds] = useState<RefundField[]>([]);
  const [termsState, setTermsState] = useState<RegistryEditState>({ dirty: false, busy: false });
  const [intakeNeeded, setIntakeNeeded] = useState(true);
  const [intakeState, setIntakeState] = useState<RegistryEditState>({ dirty: false, busy: false });
  const [intakeOpened, setIntakeOpened] = useState(() => focusField === 'intake' || ['order_terms_service_hours_per_day_required', 'order_terms_start_date_required', 'order_terms_service_days_required'].includes(detail.order_terms.code ?? ''));
  const [repairState, setRepairState] = useState<RegistryEditState>({ dirty: false, busy: false });
  const [staffState, setStaffState] = useState<RegistryEditState>({ dirty: false, busy: false });
  const [accountState, setAccountState] = useState<RegistryEditState>({ dirty: false, busy: false });
  const [orderedPricingActive, setOrderedPricingActive] = useState(false);
  const [pricingState, setPricingState] = useState<RegistryEditState>({ dirty: false, busy: false });
  const [twinsReviewAvailable, setTwinsReviewAvailable] = useState(false);
  const [profileReadbackRequired, setProfileReadbackRequired] = useState(false);
  const [refreshError, setRefreshError] = useState('');
  const previous = useRef(detail);
  const alive = useRef(true);
  const request = useRef(0);
  useEffect(() => { alive.current = true; return () => { alive.current = false; ++request.current; }; }, []);
  useEffect(() => {
    const old = previous.current;
    previous.current = detail;
    const profileUpdated = old.client.client_id === detail.client.client_id && detail.client.version > old.client.version;
    const registrationUpdated = old.beclass.record_id === detail.beclass.record_id
      && (detail.beclass.version ?? -1) > (old.beclass.version ?? -1);
    if (old.case_no === detail.case_no && (profileUpdated || registrationUpdated)) {
      views.invalidateWorkbench();
    }
    if (old.case_no !== detail.case_no || old.beclass.record_id !== detail.beclass.record_id ||
      (old.beclass.version !== detail.beclass.version && !actions.beclass.loading && !actions.beclass.applied && !actions.beclass.unknown)) setConfirmedBlankRefunds([]);
    else if (!actions.beclass.loading && !actions.beclass.applied && !actions.beclass.unknown) setConfirmedBlankRefunds(current => current.filter(field => canConfirmRefundBlank(detail, field, drafts.beclass[field])));
    setDrafts((current) => Object.fromEntries(sections.map((section) => {
      const oldValues = source(old, section);
      const nextValues = source(detail, section);
      return [section, { ...nextValues, ...Object.fromEntries(Object.keys(labels[section]).filter((field) =>
        (current[section][field] ?? null) !== (oldValues[field] ?? null)).map((field) => [field, current[section][field]])) }];
    })) as Record<Section, Draft>);
    const invalidate = (action: Action): Action => action.loading || action.applied || action.unknown ? action : ({
      ...action, preview: null, changes: {}, key: null,
      message: action.preview && !action.loading && !action.applied && !action.unknown ? '資料版本已更新，請重新預覽。' : action.message,
      messageTone: action.preview ? 'warning' : action.messageTone,
    });
    setActions((current) => ({
      profile: old.client.version === detail.client.version ? current.profile : invalidate(current.profile),
      identity: old.beclass.version === detail.beclass.version ? current.identity : invalidate(current.identity),
      beclass: old.beclass.version === detail.beclass.version ? current.beclass : invalidate(current.beclass),
      care: old.beclass.version === detail.beclass.version ? current.care : invalidate(current.care),
    }));
  }, [detail, views]);
  useEffect(() => {
    if (focusField === 'requires_cooking') {
      const target = document.getElementById('registry-beclass-requires_cooking');
      target?.scrollIntoView?.({ block: 'center' });
      target?.focus();
      return;
    }
    if (focusField) (document.getElementById(`registry-profile-${focusField}`) ?? document.getElementById(`registry-identity-${focusField}`) ?? document.getElementById(`registry-beclass-${focusField}`) ?? document.getElementById(`registry-care-${focusField}`))?.focus();
  }, [detail.case_no, focusField]);
  const changes = useMemo(() => ({ profile: diff(drafts.profile, source(detail, 'profile'), 'profile'), identity: diff(drafts.identity, source(detail, 'identity'), 'identity'), beclass: { ...diff(drafts.beclass, source(detail, 'beclass'), 'beclass'), ...Object.fromEntries(confirmedBlankRefunds.filter(field => canConfirmRefundBlank(detail, field, drafts.beclass[field])).map(field => [field, null])) }, care: diff(drafts.care, source(detail, 'care'), 'care') }), [drafts, detail, confirmedBlankRefunds]);
  const pending = Object.values(actions).some((action) => action.loading || action.applied || action.unknown) || repairState.busy || staffState.busy || intakeState.busy || accountState.busy || pricingState.busy;
  const dirty = Object.values(changes).some((value) => Object.keys(value).length > 0) || termsState.dirty || repairState.dirty || staffState.dirty || intakeState.dirty || accountState.dirty || pricingState.dirty;
  useEffect(() => { onStateChange({ dirty, busy: pending || termsState.busy }); }, [dirty, pending, termsState.busy, onStateChange]);
  const dirtySections = sections.filter(section => Object.keys(changes[section]).length > 0);
  const historicalBirthChanged = detail.beclass.birth_count_correction_mode === 'historical_service_completed'
    && Object.hasOwn(changes.beclass, 'multi_birth_count');
  const unsavedRef = useUnsavedChanges('客戶名冊', sections.flatMap(section => Object.keys(changes[section]).map(field => ({ label: `${title[section]}／${labels[section][field] ?? field}`, before: section === 'identity' ? '已遮蔽' : display(source(detail, section)[field]), after: section === 'identity' ? '已遮蔽' : display(changes[section][field]) }))), { busy: pending || termsState.busy, save: historicalBirthChanged || actions.beclass.preview?.historical_impact || changes.profile.identity_status === '補助市民' ? undefined : async () => {
    let current = detail;
    for (const section of dirtySections) {
      const updated = await apply(section, false, current);
      if (!updated) return;
      current = updated;
    }
  } });
  const update = (section: Section, field: string, value: Scalar) => {
    if (section === 'beclass') setConfirmedBlankRefunds(current => current.filter(confirmed => confirmed !== field));
    setDrafts((current) => ({ ...current, [section]: { ...current[section], [field]: value } }));
    setActions((current) => ({ ...current, [section]: idle() }));
  };
  const refresh = async (section: Section, sequence: number, preview = actions[section].preview) => {
    try {
      const result = await onRefresh();
      if (!alive.current || sequence !== request.current) return;
      const historicalBirth = preview?.historical_impact ? preview.after.multi_birth_count : undefined;
      const values = source(result, section);
      if (section === 'beclass' && historicalBirth === undefined) setConfirmedBlankRefunds([]);
      setDrafts((current) => ({
        ...current,
        [section]: historicalBirth === undefined ? { ...values } : { ...current[section], multi_birth_count: values.multi_birth_count ?? null },
      }));
      setActions((current) => ({
        ...current,
        [section]: {
          ...idle(),
          accountingPending: current[section].accountingPending,
          matchingPlanSynces: current[section].matchingPlanSynces,
          messageTone: historicalBirth === undefined || values.multi_birth_count === historicalBirth ? 'success' : 'warning',
          message: historicalBirth === undefined ? `${title[section]}已儲存。`
            : values.multi_birth_count === historicalBirth ? `正式胎數已更新為${display(values.multi_birth_count)}。`
              : `正式胎數現為${display(values.multi_birth_count)}，請核對最新資料。`,
        },
      }));
      return result;
    } catch (error) {
      if (alive.current && sequence === request.current) setActions((current) => ({ ...current, [section]: { ...current[section], applied: true, loading: false, messageTone: 'warning', message: `已儲存，但最新資料讀取失敗：${errorText(error)}` } }));
    }
  };
  const apply = async (section: Section, confirmHistorical = false, currentDetail = detail, reviewTwins = false) => {
    let approved = actions[section];
    const expectedVersion = section === 'profile' ? currentDetail.client.version : currentDetail.beclass.version ?? 0;
    if (!approved.unknown && approved.preview?.current_version !== expectedVersion) approved = idle();
    if ((section === 'profile' && profileReadbackRequired) || approved.loading || (confirmHistorical && !approved.preview)
      || (approved.preview?.historical_impact && !confirmHistorical && !approved.unknown)) return;
    const sequence = ++request.current;
    let applyStarted = false;
    setActions((current) => ({ ...current, [section]: { ...approved, loading: true, messageTone: 'status', message: '正在儲存…' } }));
    try {
      if (!approved.preview || !approved.key) {
        const submitted = section === 'profile' ? diff(drafts.profile, currentDetail.client.values, section)
          : reviewTwins ? { multi_birth_count: '雙胞胎' }
          : section === 'beclass' && historicalBirthChanged ? { multi_birth_count: changes.beclass.multi_birth_count } : changes[section];
        const result = await clientRegistryClient.preview(detail.case_no, owner(section), submitted as ClientProfileChanges | BeClassChanges, expectedVersion);
        if (!alive.current || sequence !== request.current) return;
        approved = { ...idle(), preview: result, changes: submitted, key: `client-${owner(section)}-${globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2)}` };
        if (section === 'beclass' && (historicalBirthChanged || reviewTwins) && !result.historical_impact) {
          setActions(current => ({ ...current, [section]: { ...idle(), messageTone: 'warning', message: '案件的更正資格已更新，請重新讀取案件資料。' } }));
          return;
        }
        if (result.historical_impact || result.candidate_recontact_required || (submitted as Draft).identity_status === '補助市民') {
          setActions((current) => ({ ...current, [section]: approved }));
          return;
        }
        setActions((current) => ({ ...current, [section]: { ...approved, loading: true, messageTone: 'status', message: '正在儲存…' } }));
      }
      if (!approved.preview || !approved.key) return;
      applyStarted = true;
      const receipt = await clientRegistryClient.apply(detail.case_no, owner(section), approved.changes as ClientProfileChanges | BeClassChanges, approved.preview.current_version, approved.preview.preview_fingerprint, approved.changes.identity_status === '補助市民' ? '管理員已確認補助市民資格' : '', approved.key);
      if (!alive.current || sequence !== request.current) return;
      setActions((current) => ({ ...current, [section]: {
        ...current[section], applied: true, unknown: false,
        accountingPending: approved.preview?.historical_impact ? receipt.accounting_pending ?? [] : [], matchingPlanSynces: receipt?.matching_plan_synces, messageTone: 'status', message: '已儲存，正在讀取最新資料…',
      } }));
      return await refresh(section, sequence, approved.preview);
    } catch (error) {
      if (!alive.current || sequence !== request.current) return;
      if (section === 'profile' && error instanceof ApiHttpError && error.status === 409
        && ['client_profile_version_stale', 'profile_preview_fingerprint_mismatch'].includes(error.code)) {
        setProfileReadbackRequired(true);
        setActions(current => ({ ...current, profile: { ...idle(), loading: true, message: '資料已更新，正在重新讀取…' } }));
        let message = '已重新讀取最新客戶資料，草稿已保留。請確認後再儲存。';
        try {
          await onRefresh();
          if (!alive.current || sequence !== request.current) return;
          setProfileReadbackRequired(false);
          setRefreshError('');
        } catch {
          if (!alive.current || sequence !== request.current) return;
          message = '未儲存，草稿已保留。請先重新讀取案件資料。';
          setRefreshError('最新客戶資料暫時無法讀取。');
        }
        setActions(current => ({ ...current, profile: { ...idle(), messageTone: 'warning', message } }));
        return;
      }
      const uncertain = applyStarted && (!(error instanceof ApiHttpError) || error.status >= 500 || error.status === 408);
      setActions((current) => ({ ...current, [section]: {
        ...((approved.preview?.historical_impact && !uncertain) || (error instanceof ApiHttpError && error.code === 'profile_identity_segmented_plans_require_update') ? idle() : approved),
        loading: false, unknown: uncertain,
        messageTone: uncertain ? 'warning' : 'error',
        message: uncertain ? `${errorText(error)} 請核對結果；重試使用同一筆操作識別。` : errorText(error),
      } }));
    }
  };
  const saveProfile = async () => {
    let current = detail;
    const profileChanges = diff(drafts.profile, detail.client.values, 'profile');
    if (Object.keys(profileChanges).length > 0 || Object.keys(changes.identity).length === 0) {
      const updated = await apply('profile', false, current);
      if (!updated) return;
      current = updated;
    }
    if (Object.keys(changes.identity).length > 0) await apply('identity', false, current);
  };
  const renderSection = (section: Section) => {
    const action = actions[section];
    const capabilities = section === 'profile' ? detail.client.field_capabilities : detail.beclass.field_capabilities;
    const unavailable = section !== 'profile' && detail.beclass.status !== 'ready';
    return <section className="registry-editor" aria-label={title[section]}>
      <h3>{title[section]}</h3>
      <small>資料來源：{section === 'profile' ? '客戶主檔' : detail.beclass.source_kind === 'admin_manual' ? '無 BeClass 匯入紀錄（僅支援後台人工補登；LINE 身分綁定不會自動產生問卷）' : 'BeClass 有效修正資料；保留原始匯入內容'}</small>
      {section === 'profile' && <p className="registry-section-note">基本資料空白時帶入報名資料，儲存後更新主檔。</p>}
      {section === 'profile' && !detail.client.field_capabilities.identity_status?.editable && <dl className="registry-information-fields"><div><dt>補助身分（唯讀）</dt><dd className={(detail.import_field_issues ?? []).some(issue => issue.owner === 'client_profile' && issue.field === 'identity_status') ? 'source-issue' : undefined}>{display(detail.client.values.identity_status)}{(detail.import_field_issues ?? []).filter(issue => issue.owner === 'client_profile' && issue.field === 'identity_status').map(issue => <small key={`${issue.source}-${issue.code}`}> {issue.message}</small>)}</dd></div></dl>}
      {section === 'beclass' && <><p>退款帳戶：{detail.beclass.status !== 'ready' ? '來源待確認' : detail.beclass.values?.refund_account_status === 'complete' ? '已登錄' : '待補齊'}</p><p>缺少銀行或帳號時為待補，儲存不會更動既有退款快照。</p></>}
      {unavailable ? <p>{detail.beclass.status === 'duplicate_binding' ? '同一案件綁定多筆 BeClass，請先處理綁定異常。' : '此案件尚無可編輯的 BeClass 資料。'}</p> : <>
        {section === 'care' && <p className="registry-section-note">樓層費總額請在下方訂單條件登錄。</p>}
        <div className="registry-fields">{Object.entries(labels[section]).map(([field, label]) => {
          const draftValue = drafts[section][field] ?? '';
          const formalValue = detail.beclass.values?.multi_birth_count;
          const defaultBirth = section === 'beclass' && field === 'multi_birth_count'
            && (formalValue == null || formalValue.trim() === '');
          const value = defaultBirth && typeof draftValue === 'string' && !draftValue.trim() ? '單胞胎' : draftValue;
          const capability = capabilities[field];
          if (field === 'identity_status' && !capability?.editable) return null;
          if (field === 'district' && capability?.reason === 'non_citizen_not_applicable') return null;
          const options = capability?.options;
          const disabled = pending || termsState.busy || capability?.editable === false;
          const id = `registry-${section === 'care' ? 'care' : owner(section)}-${field}`;
          const issues = (detail.import_field_issues ?? []).filter((issue) => issue.owner === (field === 'requires_cooking' ? 'order_terms' : section === 'profile' ? 'client_profile' : 'client_beclass') && issue.field === field);
          const issueProps = issues.length ? { 'aria-invalid': true as const, 'aria-describedby': `${id}-issue` } : {};
          const refundField = section === 'beclass' && (field === 'refund_bank_code' || field === 'refund_account_no') ? field : null;
          const confirmBlank = refundField !== null && canConfirmRefundBlank(detail, refundField, value);
          const textAgreement = field === 'stair_floor_fee_mode';
          const control = field === 'birth_order' ? <select {...issueProps} id={id} aria-label={label} disabled={disabled} value={String(value)} onChange={(event) => update(section, field, event.target.value || null)}>
            <option value="">未登錄</option>
            {value && !birthOrderOptions.includes(String(value)) && <option value={String(value)} disabled>{String(value)}（既有值，待修正）</option>}
            {birthOrderOptions.map((option) => <option key={option} value={option}>{option}</option>)}
          </select> : field === 'requires_cooking' ? <select {...issueProps} aria-label={label} id={id} disabled={disabled} value={value === true ? 'yes' : value === false ? 'no' : ''} onChange={(event) => update(section, field, event.target.value === '' ? null : event.target.value === 'yes')}><option value="">尚未確認（可先保留）</option><option value="yes">需要下廚</option><option value="no">不需下廚</option></select> : field === 'ingredient_purchase' ? <select {...issueProps} id={id} disabled={disabled} value={String(value)} onChange={(event) => update(section, field, event.target.value || null)}><option value="">未登錄</option><option value="需月嫂代購(實報實銷)">需月嫂代購(實報實銷)</option><option value="自行準備">自行準備</option></select> : field === 'holiday_double_pay' ? <select {...issueProps} id={id} disabled={disabled} value={String(value)} onChange={(event) => update(section, field, event.target.value || null)}><option value="">未登錄</option><option value="是">是</option><option value="否">否</option></select> : options ? <select {...issueProps} id={id} aria-label={defaultBirth ? label : undefined}
            aria-describedby={defaultBirth ? [issueProps['aria-describedby'], `${id}-birth-default`].filter(Boolean).join(' ') : issueProps['aria-describedby']}
            disabled={disabled} value={String(value)} onChange={(event) => update(section, field,
              defaultBirth && event.target.value === '單胞胎' ? formalValue ?? null : event.target.value)}>
            {field === 'district' ? <option value="">未登錄</option> : <option value="" disabled>請選擇</option>}{value && !options.includes(String(value)) && <option value={String(value)} disabled>{String(value)}{field !== 'identity_status' && '（既有值，待修正）'}</option>}{options.map((option) => <option key={option}>{option}</option>)}
          </select> : typeof source(detail, section)[field] === 'boolean' && !textAgreement ? <select {...issueProps} id={id} value={value === '' || value === null ? '' : String(value)} disabled={disabled} onChange={(event) => update(section, field, event.target.value === '' ? null : event.target.value === 'true')}><option value="">未登錄</option><option value="true">是</option><option value="false">否</option></select>
            : typeof source(detail, section)[field] === 'number' && !textAgreement ? <input {...issueProps} id={id} type="number" disabled={disabled} value={String(value)} onChange={(event) => update(section, field, event.target.value === '' ? null : Number(event.target.value))} />
            : section === 'care' || ['notes', 'admin_notes', 'reject_reason'].includes(field)
              ? <textarea {...issueProps} id={id} disabled={disabled} rows={2} maxLength={field === 'reject_reason' ? 500 : 2000} value={textAgreement && typeof value !== 'string' ? display(value) : String(value)} onChange={(event) => update(section, field, event.target.value)} />
              : <input {...issueProps} id={id} disabled={disabled} autoComplete={field === 'refund_account_no' ? 'off' : undefined} type={field === 'email' ? 'email' : field === 'due_month' || field === 'birth_date' ? 'date' : 'text'} maxLength={field === 'email' || field === 'service_type' ? 100 : undefined} value={String(value)} onChange={(event) => update(section, field, event.target.value)} />;
          return <label key={field} htmlFor={id}>{label}{control}{defaultBirth && <small id={`${id}-birth-default`}>未登錄，目前依單胞胎計價</small>}{issues.length > 0 && <small id={`${id}-issue`} className="source-issue">{issues.map((issue) => issue.message).join('；')}</small>}{confirmBlank && refundField !== null && <button type="button" aria-label="確認此欄留空" disabled={disabled} aria-pressed={confirmedBlankRefunds.includes(refundField)} onClick={() => { setConfirmedBlankRefunds(current => current.includes(refundField) ? current.filter(confirmed => confirmed !== refundField) : [...current, refundField]); setActions(current => ({ ...current, beclass: idle() })); }}>確認此欄留空</button>}{capability?.editable === false && <small>{capability.reason === 'multi_birth_count_locked_after_service_start' ? '服務已開始，胎數會影響費率，不能在此直接修改。' : '此欄位目前不可修改。'}</small>}{section === 'care' && detail.order_information.field_issues[field] && <small className="source-issue">來源內容無法判定，請核對後補登。</small>}{field === 'identity_status' && <small>儲存後會依所選身分重算客戶應付、月嫂薪資及補助。改為補助市民前，管理員須確認客戶符合補助資格。</small>}</label>;
        })}{section === 'profile' && <label htmlFor="registry-identity-id_number">身分證字號<input aria-invalid={(detail.import_field_issues ?? []).some(issue => issue.owner === 'client_beclass' && issue.field === 'id_number') || undefined} aria-describedby={(detail.import_field_issues ?? []).some(issue => issue.owner === 'client_beclass' && issue.field === 'id_number') ? 'registry-identity-id_number-issue' : undefined} id="registry-identity-id_number" autoComplete="off" maxLength={10} value={String(drafts.identity.id_number ?? '')} disabled={pending || termsState.busy || detail.beclass.status !== 'ready' || detail.beclass.field_capabilities.id_number?.editable === false} onChange={event => update('identity', 'id_number', event.target.value)} />{(detail.import_field_issues ?? []).some(issue => issue.owner === 'client_beclass' && issue.field === 'id_number') && <small id="registry-identity-id_number-issue" className="source-issue">{(detail.import_field_issues ?? []).filter(issue => issue.owner === 'client_beclass' && issue.field === 'id_number').map(issue => issue.message).join('；')}</small>}{detail.beclass.status !== 'ready' && <small>報名來源尚未確認，暫時無法修改身分證字號。</small>}</label>}</div>
        <div className="registry-actions">
          <button type="button" disabled={pending || termsState.busy} onClick={() => { if (section === 'beclass') setConfirmedBlankRefunds([]); setDrafts((current) => ({ ...current, [section]: { ...source(detail, section) }, ...(section === 'profile' ? { identity: { ...source(detail, 'identity') } } : {}) })); setActions((current) => ({ ...current, [section]: idle(), ...(section === 'profile' ? { identity: idle() } : {}) })); }}>取消變更</button>
          <button type="button" disabled={pending || termsState.busy || (section === 'profile' && profileReadbackRequired)} onClick={() => void (section === 'profile' ? saveProfile() : apply(section, Boolean(action.preview?.historical_impact)))}>
            {action.preview?.historical_impact ? '確認歷史胎數更正'
              : section === 'profile' && action.preview?.after.identity_status === '補助市民' ? '確認補助資格並儲存'
              : section === 'profile' && action.preview?.candidate_recontact_required ? '確認身分轉換並儲存'
              : section === 'profile' && changes.profile.identity_status === '補助市民' ? '預覽身分轉換'
              : section === 'beclass' && historicalBirthChanged ? '預覽歷史胎數更正' : '儲存'}
          </button>
          {section === 'beclass' && twinsReviewAvailable && !action.preview
            && detail.beclass.birth_count_correction_mode === 'historical_service_completed'
            && detail.beclass.field_capabilities.multi_birth_count?.editable
            && detail.beclass.values?.multi_birth_count === '雙胞胎' && !historicalBirthChanged && (
            <button type="button" disabled={pending || termsState.busy || pricingState.dirty}
              onClick={() => void apply('beclass', false, detail, true)}>預覽雙胞胎薪資差額</button>
          )}
          {action.applied && !action.loading && <button type="button" onClick={() => { const sequence = ++request.current; setActions((current) => ({ ...current, [section]: { ...current[section], loading: true } })); void refresh(section, sequence); }}>重新讀取已儲存資料</button>}
          {action.unknown && !action.loading && <button type="button" onClick={() => void apply(section)}>確認同一筆儲存結果</button>}
        </div>
        {action.preview && <div className="registry-preview"><strong>即將變更：</strong><dl>{Object.keys(action.preview.after).map((field) => <div key={field}><dt>{labels[section][field] ?? field}</dt><dd>{display(action.preview!.before[field])} → {display(action.preview!.after[field])}</dd></div>)}</dl></div>}
        {section === 'profile' && action.preview?.after.identity_status === '補助市民' && <div className="registry-preview">
          <strong>確認補助資格後才儲存</strong>
          {action.preview.identity_pricing_impact ? <dl>
            <div><dt>客戶應付</dt><dd>{display(action.preview.identity_pricing_impact.before.client_amount)} → {display(action.preview.identity_pricing_impact.after.client_amount)}</dd></div>
            <div><dt>月嫂薪資</dt><dd>{display(action.preview.identity_pricing_impact.before.staff_total_amount)} → {display(action.preview.identity_pricing_impact.after.staff_total_amount)}</dd></div>
            <div><dt>政府補助</dt><dd>{display(action.preview.identity_pricing_impact.before.subsidy_amount)} → {display(action.preview.identity_pricing_impact.after.subsidy_amount)}</dd></div>
          </dl> : <p>尚未有可計價的服務資料，後續將依補助市民政策計價。</p>}
        </div>}
        {section === 'profile' && action.preview?.candidate_recontact_required && <FeedbackBanner variant="warning" role="alert">本案已有候選月嫂。身分轉換後請確認是否需重新寄送更新後的案件資訊及詢問期間；原聯絡紀錄保留。</FeedbackBanner>}
        {action.preview?.historical_impact && <HistoricalCorrectionAccounting impact={action.preview.historical_impact} />}
        {action.message && <FeedbackBanner variant={action.messageTone} role="status">{action.message}</FeedbackBanner>}
        {action.matchingPlanSynces?.filter(sync=>matchingPlanSyncResultText(sync)).map(sync=>{
          const nextStep = matchingPlanSyncNextStep(sync);
          return <FeedbackBanner key={sync.case_no} variant={sync.status==='synced'?'success':'warning'} role={sync.status==='synced'?'status':'alert'}>
            案件 {sync.case_no}：{matchingPlanSyncResultText(sync)}
            {sync.case_no!==detail.case_no && sync.status!=='synced' && <a href={`#order-workbench-v2?case=${encodeURIComponent(sync.case_no)}&work=${nextStep.work}`}>{nextStep.label}</a>}
          </FeedbackBanner>;
        })}
        {!action.preview?.historical_impact && <HistoricalAccountingPending pending={action.accountingPending} />}
        {section === 'profile' && <>
          {actions.identity.message && <FeedbackBanner variant={actions.identity.messageTone} role="status">{actions.identity.message}</FeedbackBanner>}
          {actions.identity.applied && !actions.identity.loading && <button type="button" onClick={() => { const sequence = ++request.current; setActions(current => ({ ...current, identity: { ...current.identity, loading: true } })); void refresh('identity', sequence); }}>重新讀取已儲存身分證資料</button>}
          {actions.identity.unknown && !actions.identity.loading && <button type="button" onClick={() => void apply('identity')}>確認同一筆身分證儲存結果</button>}
        </>}
      </>}
    </section>;
  };
  const bootstrapRequired = ['client_finance_bootstrap_required', 'order_terms_start_date_required', 'order_terms_service_days_required'].includes(detail.order_terms.code ?? '') || detail.finance.code === 'client_finance_bootstrap_required';
  const orderTermsIssues = (detail.import_field_issues ?? []).filter((issue) => issue.owner === 'order_terms');
  const editableTerms = detail.order_terms.status === 'ready' && !intakeOpened ? detail.order_terms.data : null;
  const persistedOrderedPricing = !!detail.order_terms.data?.terms.ordered_pricing_choices?.length || !!detail.order_terms.data?.terms.service_day_quotas?.length;
  const refreshRelated = async () => {
    try { await onRefresh(); setRefreshError(''); setProfileReadbackRequired(false); }
    catch (error) { setRefreshError(`最新案件資料讀取失敗：${errorText(error)}`); }
  };
  const refreshTerms = async () => {
    views.invalidateWorkbench();
    views.invalidateSchedulingMonths();
    await refreshRelated();
  };
  const refreshIntake = async () => {
    views.invalidateWorkbench();
    await onRefresh();
    setRefreshError('');
  };
  return <div ref={unsavedRef} className="client-registry-page client-registry-detail-editor" aria-label={`${detail.case_no} 案件資料編輯`}>
    {refreshError && <FeedbackBanner variant="error">{refreshError}<button type="button" onClick={() => void refreshRelated()}>重新讀取案件資料</button></FeedbackBanner>}
    {renderSection('profile')}
    {renderSection('beclass')}{renderSection('care')}
    <section id="registry-order-terms" className="registry-editor"><h3>目前訂單條件</h3><dl className="registry-information-fields">{Object.entries({planned_start_date: '整案預計開始日', planned_end_date: '整案預計結束日', actual_start_date: '整案實際開始日', actual_end_date: '整案實際結束日'}).map(([field, label]) => <div key={field}><dt>{label}</dt><dd>{detail.order_dates?.[field as keyof NonNullable<typeof detail.order_dates>] ?? '尚未登錄'}</dd></div>)}</dl><p>服務方式（排班參考）：{detail.service_type ?? '尚未登錄'}</p>
      <fieldset disabled={pending && !intakeState.busy} className="registry-terms-fieldset">{intakeOpened ? <OrderIntakeRepairPanel caseNo={detail.case_no} repairServiceTime registry issues={orderTermsIssues} focusMissing={focusField === 'intake'} onChanged={refreshIntake} onEditStateChange={setIntakeState} onNeedsRepair={setIntakeNeeded} /> : editableTerms
        ? <OrderTermsMutationPanel caseNo={detail.case_no} query={editableTerms} fromRegistry onObserved={refreshTerms} onEditStateChange={setTermsState} onOrderedPricingActiveChange={setOrderedPricingActive} segmentationDisabled={pricingState.dirty || pricingState.busy} focusField={focusField} />
        : <OrderTermsUnavailableNote caseNo={detail.case_no} code={detail.order_terms.code} />}
      </fieldset>{bootstrapRequired && (!intakeOpened || !intakeNeeded) && <fieldset disabled={Object.values(actions).some((action) => action.loading || action.applied || action.unknown) || termsState.busy || intakeState.busy || accountState.busy || pricingState.busy} className="registry-terms-fieldset"><CaseArchitectureBootstrapRepairPanel caseNo={detail.case_no} onCompleted={async () => {
        views.invalidateWorkbench();
        views.invalidateSchedulingMonths();
        await onRefresh();
      }} onEditStateChange={setRepairState} /></fieldset>}
      {intakeOpened && !intakeNeeded && detail.order_terms.status === 'ready' && <button type="button" disabled={pending || intakeState.dirty} onClick={() => setIntakeOpened(false)}>編輯完整服務條件</button>}
    </section>
    <ClientRegistryVirtualAccount key={`virtual-account:${detail.case_no}`} caseNo={detail.case_no} disabled={Object.values(actions).some(action => action.loading || action.applied || action.unknown) || termsState.busy || repairState.busy || staffState.busy || intakeState.busy || pricingState.busy} onRefresh={onRefresh} onStateChange={setAccountState} />
    {!persistedOrderedPricing && !orderedPricingActive && <CasePricingAdjustmentPanel caseNo={detail.case_no} revision={detail} disabled={Object.values(actions).some(action => action.loading || action.applied || action.unknown) || termsState.busy || repairState.busy || staffState.busy || intakeState.busy || accountState.busy} onCommitted={refreshRelated} onStateChange={setPricingState} onTwinsReviewAvailable={setTwinsReviewAvailable} />}
    <section className="registry-editor"><h3>客戶帳務</h3>{detail.finance.status === 'ready' && detail.finance.values
      ? <dl className="registry-information-fields">{Object.entries(financeLabels).map(([field, label]) => <div key={field}><dt>{label}</dt><dd>{display(detail.finance.values![field as keyof typeof detail.finance.values])}</dd></div>)}</dl>
      : <p>{detail.finance.code === 'client_finance_bootstrap_required' ? '尚未建立客戶帳務資料。' : '客戶帳務暫時無法讀取，請重新整理。'}</p>}
      <ClientRegistryAccountingSummary caseNo={detail.case_no} revision={detail} />
    </section>
    <ClientRegistryServiceStaff key={detail.case_no} caseNo={detail.case_no} revision={detail} disabled={Object.values(actions).some((action) => action.loading || action.applied || action.unknown) || termsState.busy || repairState.busy || intakeState.busy || accountState.busy || pricingState.busy} onCommitted={refreshRelated} onStateChange={setStaffState} onOpenServiceArrangement={onOpenServiceArrangement} />
    <ClientChangeHistory detail={detail} />
  </div>;
};
