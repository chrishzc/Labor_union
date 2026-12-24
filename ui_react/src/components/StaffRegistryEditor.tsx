import { ApiHttpError } from '../api/shared/typed_errors';
import { useUnsavedChanges, useUnsavedDraft } from './UnsavedChanges';
import React, { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { StaffProfile } from '../api/staff_profile/staff_profile_schemas';
import { staffRegistryClient } from '../api/staff_registry/staff_registry_client';
import type { StaffBankCommand, StaffBankPreview, StaffProfileMutationPreview } from '../api/staff_registry/staff_registry_schemas';
import { adaptStaffProfile } from '../adapters/staff/staff_profile_adapter';

const fields: Array<[keyof StaffProfile, string]> = [['union_no', '工會編號'], ['name', '姓名'], ['identity_card', '身分證'], ['phone', '手機'], ['telephone', '市話'], ['telephone_extension', '分機'], ['email', 'Email'], ['birthday', '生日'], ['city', '縣市'], ['zip_code', '郵遞區號'], ['address', '地址'], ['education', '學歷'], ['emergency_contact_name', '緊急聯絡人'], ['emergency_contact_phone', '緊急聯絡電話'], ['admin_notes', '行政註記']];
const profileFieldGroups = [
  { title: '基本資料', fields: fields.filter(([field]) => ['union_no', 'name', 'identity_card', 'birthday', 'education'].includes(field)) },
  { title: '聯絡方式與地址', fields: fields.filter(([field]) => ['phone', 'telephone', 'telephone_extension', 'email', 'city', 'zip_code', 'address'].includes(field)) },
  { title: '緊急聯絡與行政註記', fields: fields.filter(([field]) => ['emergency_contact_name', 'emergency_contact_phone', 'admin_notes'].includes(field)) },
];
const apiField = (field: keyof StaffProfile) => field === 'telephone' ? 'tel' : field === 'telephone_extension' ? 'tel_ext' : field;
type Props = { profile: StaffProfile; onUpdated: () => Promise<void> | void };

export const StaffRegistryEditor: React.FC<Props> = ({ profile, onUpdated }) => {
  const profileSaveGuidanceId = useId();
  const bankSaveGuidanceId = useId();
  const bankReasonRef = useRef<HTMLInputElement>(null);
  const [profileError, setProfileError] = useState(false);
  const [bankError, setBankError] = useState(false);
  const [draft, setDraft] = useState<Record<string, string>>(() => Object.fromEntries(
    fields.map(([field]) => [field, String(profile[field] ?? '')]),
  ));
  const previousProfile = useRef(profile);
  const profileCommittedVersion = useRef<number | null>(null);
  const [profileReadbackRequired, setProfileReadbackRequired] = useState(false);
  const [profileReason, setProfileReason] = useState('');
  const [profilePreview, setProfilePreview] = useState<StaffProfileMutationPreview | null>(null);
  const [profileMessage, setProfileMessage] = useState<string | null>(null);
  const [operation, setOperation] = useState<StaffBankCommand['operation']>('add');
  const [accountId, setAccountId] = useState(''); const [successorId, setSuccessorId] = useState('');
  const [bankCode, setBankCode] = useState(''); const [branchCode, setBranchCode] = useState(''); const [accountNo, setAccountNo] = useState(''); const [primary, setPrimary] = useState(false);
  const [bankReason, setBankReason] = useState(''); const [bankPreview, setBankPreview] = useState<StaffBankPreview | null>(null); const [bankMessage, setBankMessage] = useState<string | null>(null);
  const [profileApplyKey, setProfileApplyKey] = useState<string | null>(null); const [bankApplyKey, setBankApplyKey] = useState<string | null>(null);
  const [profileBusy, setProfileBusy] = useState(false); const [bankBusy, setBankBusy] = useState(false);
  const activeStaffIdRef = useRef<number | null>(profile.staff_id);
  const profileInFlightRef = useRef<symbol | null>(null);
  const bankInFlightRef = useRef<symbol | null>(null);
  useLayoutEffect(() => {
    activeStaffIdRef.current = profile.staff_id;
    return () => {
      activeStaffIdRef.current = null;
      profileInFlightRef.current = null;
      bankInFlightRef.current = null;
    };
  }, [profile.staff_id]);
  const mutationKey = (scope: string) => `${scope}-${globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2)}`;
  useEffect(() => {
    const previous = previousProfile.current;
    previousProfile.current = profile;
    const sameStaff = previous.staff_id === profile.staff_id;
    const committedReadback = profileCommittedVersion.current !== null && profile.profile_version >= profileCommittedVersion.current;
    if (!sameStaff || committedReadback) profileCommittedVersion.current = null;
    setDraft(current => Object.fromEntries(fields.map(([field]) => {
      const before = String(previous[field] ?? '');
      return [field, sameStaff && !committedReadback && current[field] !== before ? current[field] : String(profile[field] ?? '')];
    })));
    if (!sameStaff) {
      setProfilePreview(null); setProfileApplyKey(null); setProfileReadbackRequired(false);
      setProfileReason(''); setProfileMessage(null); setProfileError(false);
      setProfileBusy(false); setBankBusy(false);
      setOperation('add'); setAccountId(''); setSuccessorId('');
      setBankCode(''); setBranchCode(''); setAccountNo(''); setPrimary(false);
      setBankReason(''); setBankMessage(null); setBankError(false);
    }
    if (!sameStaff || previous.bank_accounts_version !== profile.bank_accounts_version) {
      setBankPreview(null); setBankApplyKey(null);
    }
  }, [profile]);
  const changes = useMemo(() => Object.fromEntries(fields.filter(([field]) => draft[String(field)] !== String(profile[field] ?? '')).map(([field]) => [apiField(field), draft[String(field)] || null])), [draft, profile]);
  const unsavedRef = useUnsavedChanges('月嫂個人與聯絡資料', fields.filter(([field]) => draft[String(field)] !== undefined && draft[String(field)] !== String(profile[field] ?? '')).map(([field, label]) => ({ label, before: String(profile[field] ?? '') || '未填寫', after: draft[String(field)] || '未填寫' })).concat(profileReason ? [{ label: '備註', before: '未填寫', after: profileReason }] : []), { busy: profileBusy, save: () => applyProfile(true) });
  const bankUnsavedRef = useUnsavedDraft('月嫂銀行帳戶', { '動作': operation, '帳戶': accountId, '接續帳戶': successorId, '銀行代碼': bankCode, '分行代碼': branchCode, '新帳號已輸入（不顯示內容）': !!accountNo, '主要帳戶': primary, '異動原因': bankReason }, { busy: bankBusy, resetKey: profile.bank_accounts_version });
  const bankAccountLabels = adaptStaffProfile(profile).bankAccountLabels;
  const previewAccountNo = operation === 'add' || operation === 'replace'
    ? accountNo
    : profile.bank_accounts.find(account => String(account.account_id) === accountId)?.account_no;
  const missingBankFields = [
    ...(operation !== 'add' && !accountId ? ['帳戶'] : []),
    ...(['add', 'replace'].includes(operation) ? [!bankCode.trim() ? '銀行代碼' : '', !branchCode.trim() ? '分行代碼' : '', !accountNo.trim() ? '完整新帳號' : ''].filter(Boolean) : []),
  ];
  const selectPrimary = (id: string) => profile.bank_accounts.find(account => String(account.account_id) === id)?.is_primary ?? false;
  const clearBankSelectionPreview = () => {
    setBankPreview(null); setBankApplyKey(null); setBankMessage(null); setBankError(false);
  };
  const changeBankOperation = (next: StaffBankCommand['operation']) => {
    setOperation(next);
    setSuccessorId('');
    setPrimary(next === 'replace' && selectPrimary(accountId));
    clearBankSelectionPreview();
  };
  const changeBankAccount = (id: string) => {
    setAccountId(id);
    setSuccessorId('');
    if (operation === 'replace') setPrimary(selectPrimary(id));
    clearBankSelectionPreview();
  };
  const command = (): StaffBankCommand => ({ operation, ...(operation !== 'add' ? { account_id: Number(accountId) } : {}), ...(['add', 'replace'].includes(operation) ? { bank_code: bankCode, branch_code: branchCode, account_no: accountNo, is_primary: primary } : {}), ...(operation === 'deactivate' && successorId ? { successor_account_id: Number(successorId) } : {}) });
  const readFreshProfile = async (isCurrent: () => boolean) => {
    try {
      await onUpdated();
      if (!isCurrent()) return;
      setProfileReadbackRequired(false);
      setProfileMessage('已重新讀取最新月嫂資料，草稿已保留。請確認後再儲存。');
    } catch {
      if (!isCurrent()) return;
      setProfileMessage('未儲存，草稿已保留。請先重新讀取月嫂資料。');
    }
  };
  const applyProfile = async (preparePreview = true) => {
    if (profileInFlightRef.current || profileBusy || profileReadbackRequired || ((!profilePreview || !profileApplyKey) && !preparePreview)) return;
    const targetStaffId = profile.staff_id;
    const flight = Symbol();
    profileInFlightRef.current = flight;
    const isCurrent = () => activeStaffIdRef.current === targetStaffId && profileInFlightRef.current === flight;
    try {
      setProfileError(false); setProfileBusy(true); setProfileMessage('正在儲存…');
      let approved = profilePreview;
      let key = profileApplyKey;
      if (!approved || !key) {
        approved = await staffRegistryClient.previewProfile(profile.staff_id, changes, profile.profile_version);
        if (!isCurrent()) return;
        key = mutationKey('staff-profile');
        setProfilePreview(approved); setProfileApplyKey(key);
      }
      await staffRegistryClient.applyProfile(profile.staff_id, changes, approved.current_version, approved.preview_fingerprint, profileReason.trim(), key);
      if (!isCurrent()) return;
      profileCommittedVersion.current = approved.current_version + 1;
      setProfileReason(''); setProfilePreview(null); setProfileApplyKey(null);
      await onUpdated();
      if (isCurrent()) setProfileMessage('個人資料已儲存。');
    } catch (error) {
      if (!isCurrent()) return;
      setProfileError(true);
      if (error instanceof ApiHttpError && error.status === 409
        && ['staff_profile_stale_version', 'staff_profile_stale_preview'].includes(error.code)) {
        setProfilePreview(null); setProfileApplyKey(null); setProfileReadbackRequired(true);
        await readFreshProfile(isCurrent);
      } else {
        setProfileMessage(error instanceof Error ? error.message : '儲存結果未確認，請用相同預覽重試或重新查詢。');
      }
    } finally { if (isCurrent()) { profileInFlightRef.current = null; setProfileBusy(false); } }
  };
  const applyBank = async () => {
    if (bankInFlightRef.current || bankBusy) return;
    if (missingBankFields.length) { setBankError(true); setBankMessage(`請填寫或選擇${missingBankFields.join('、')}。`); return; }
    const targetStaffId = profile.staff_id;
    const flight = Symbol();
    bankInFlightRef.current = flight;
    const isCurrent = () => activeStaffIdRef.current === targetStaffId && bankInFlightRef.current === flight;
    try {
      setBankError(false); setBankBusy(true); setBankMessage('正在儲存…');
      const approved = bankPreview ?? await staffRegistryClient.previewBank(profile.staff_id, command(), profile.bank_accounts_version);
      if (!isCurrent()) return;
      const key = bankApplyKey ?? mutationKey('staff-bank');
      setBankPreview(approved); setBankApplyKey(key);
      await staffRegistryClient.applyBank(profile.staff_id, command(), profile.bank_accounts_version, approved.preview_fingerprint, bankReason.trim(), key);
      if (!isCurrent()) return;
      if (operation === 'deactivate') { setAccountId(''); setSuccessorId(''); }
      setAccountNo(''); setBankReason(''); setBankPreview(null); setBankApplyKey(null);
      await onUpdated();
      if (isCurrent()) setBankMessage('銀行帳戶已儲存，完整帳號已從輸入欄清除。');
    } catch (error) {
      if (!isCurrent()) return;
      setBankError(true); setAccountNo(''); setBankPreview(null); setBankApplyKey(null);
      await onUpdated();
      if (isCurrent()) setBankMessage(error instanceof Error ? `${error.message}；已重新查詢，完整帳號已清除。` : '儲存結果未確認；已重新查詢，完整帳號已清除。');
    } finally { if (isCurrent()) { bankInFlightRef.current = null; setBankBusy(false); } }
  };
  return <div className="staff-registry-editors"><section ref={unsavedRef} className="staff-holiday-op-card"><h3 className="staff-op-title">✏️ 編輯個人與聯絡資料</h3><p className="staff-op-hint">修改欄位後按「儲存」；備註可選填。</p><p>登錄日期：{profile.registered_at?.slice(0, 10) ?? '尚未登錄'}</p><div className="staff-profile-fields">{profileFieldGroups.map(({ title, fields: groupedFields }) => <fieldset className="staff-profile-fieldset" key={title}><legend>{title}</legend><div className="staff-op-grid">{groupedFields.map(([field, label]) => <label className="staff-op-field" data-profile-field={String(field)} key={String(field)}>{label}<input disabled={profileBusy} maxLength={field === 'union_no' ? 50 : undefined} placeholder={field === 'union_no' ? '例如 A001，可包含英文與數字' : undefined} value={draft[String(field)] ?? ''} onChange={(event) => { setDraft((value) => ({ ...value, [String(field)]: event.target.value })); setProfilePreview(null); setProfileApplyKey(null); setProfileMessage(null); }} /></label>)}</div></fieldset>)}</div><label className="staff-op-field">備註（選填）<input aria-label="個人資料備註（選填）" placeholder="有需要補充的內容再填寫" disabled={profileBusy} value={profileReason} maxLength={500} onChange={(event) => { setProfileReason(event.target.value); if (profileError) { setProfileError(false); setProfileMessage(null); } }} /></label><p id={profileSaveGuidanceId} className="staff-op-hint">{profileBusy ? '正在處理，請稍候。' : !Object.keys(changes).length ? '請先修改要儲存的資料。' : !profilePreview ? '可直接儲存；備註可留白。' : '預覽完成，可直接確認儲存；備註可留白。'}</p><div className="staff-op-actions"><button type="button" className="staff-secondary-btn" disabled={profileBusy} onClick={() => { setDraft(Object.fromEntries(fields.map(([field]) => [String(field), String(profile[field] ?? '')]))); setProfileReason(''); setProfilePreview(null); setProfileApplyKey(null); setProfileMessage(null); }}>取消變更</button><button type="button" className="staff-primary-btn" aria-describedby={profileSaveGuidanceId} disabled={profileBusy || profileReadbackRequired || !Object.keys(changes).length} onClick={() => void applyProfile()}>儲存</button>{profileReadbackRequired && <button type="button" disabled={profileBusy} onClick={() => {
      if (profileInFlightRef.current) return;
      const flight = Symbol();
      const targetStaffId = profile.staff_id;
      profileInFlightRef.current = flight;
      const isCurrent = () => activeStaffIdRef.current === targetStaffId && profileInFlightRef.current === flight;
      setProfileBusy(true);
      void readFreshProfile(isCurrent).finally(() => {
        if (isCurrent()) { profileInFlightRef.current = null; setProfileBusy(false); }
      });
    }}>重新讀取月嫂資料</button>}</div>{profilePreview && <div aria-label="個資變更預覽">{Object.keys(profilePreview.after).map(field => <p key={field}><strong>{fields.find(([key]) => apiField(key) === field)?.[1] ?? field}</strong>：{String(profilePreview.before[field] ?? '未設定')} → {String(profilePreview.after[field] ?? '未設定')}</p>)}</div>}{profileMessage && <p role={profileError ? "alert" : "status"} className={profileError ? "staff-op-error" : undefined}>{profileMessage}</p>}</section><section ref={bankUnsavedRef} className="staff-holiday-op-card staff-bank-card"><h3 className="staff-op-title">🏦 管理銀行帳戶</h3><div className="staff-bank-summary"><h4 className="staff-profile-subheading">目前銀行帳戶</h4>{bankAccountLabels.length ? <ul className="staff-bank-list" aria-label="銀行帳戶">{bankAccountLabels.map((account, index) => <li key={profile.bank_accounts[index].account_id}><strong>帳戶 {index + 1}</strong><span>{account}</span></li>)}</ul> : <p className="staff-bank-empty">尚未登錄銀行帳戶</p>}</div><div className="staff-bank-editor"><h4 className="staff-profile-subheading">帳戶異動</h4><p>可新增、更換、停用帳戶或設定主要帳戶。可直接核對已登錄的完整帳號。新增或更換時請輸入完整帳號。</p>{(!bankMessage || bankPreview) && <p id={bankSaveGuidanceId} className="staff-op-hint">{missingBankFields.length ? `請先填寫或選擇${missingBankFields.join('、')}；` : bankPreview ? (bankReason.trim() ? '預覽完成，可確認儲存。' : '可直接儲存；備註可留白。') : '資料已填齊，可直接儲存。'}</p>}<div className="staff-op-grid"><label className="staff-op-field">動作<select disabled={bankBusy} value={operation} onChange={(event) => changeBankOperation(event.target.value as StaffBankCommand['operation'])}><option value="add">新增帳戶</option><option value="replace">更換帳戶</option><option value="set_primary">設為主要帳戶</option><option value="deactivate">停用帳戶</option></select></label>{operation !== 'add' && <label className="staff-op-field">帳戶<select disabled={bankBusy} value={accountId} onChange={(event) => changeBankAccount(event.target.value)}><option value="">請選擇</option>{profile.bank_accounts.map((account) => <option key={account.account_id} value={account.account_id}>{account.account_no ? `帳號 ${account.account_no}` : (account.account_last4 ? `末四碼 ${account.account_last4}` : `帳戶 #${account.account_id}`)}{account.is_active ? '' : '（已停用）'}</option>)}</select></label>}{['add', 'replace'].includes(operation) && <><label className="staff-op-field">銀行代碼<input disabled={bankBusy} inputMode="numeric" value={bankCode} onChange={(event) => { setBankCode(event.target.value); setBankPreview(null); setBankApplyKey(null); setBankMessage(null); }} /></label><label className="staff-op-field">分行代碼<input disabled={bankBusy} inputMode="numeric" value={branchCode} onChange={(event) => { setBranchCode(event.target.value); setBankPreview(null); setBankApplyKey(null); setBankMessage(null); }} /></label><label className="staff-op-field">完整新帳號<input disabled={bankBusy} type="text" autoComplete="off" inputMode="numeric" value={accountNo} onChange={(event) => { setAccountNo(event.target.value); setBankPreview(null); setBankApplyKey(null); setBankMessage(null); }} /></label><label className="staff-op-field"><span>主要帳戶</span><input disabled={bankBusy} type="checkbox" checked={primary} onChange={(event) => { setPrimary(event.target.checked); setBankPreview(null); setBankApplyKey(null); setBankMessage(null); }} /></label></>}{operation === 'deactivate' && <label className="staff-op-field">主要帳戶接替者（需要時）<select disabled={bankBusy} value={successorId} onChange={(event) => { setSuccessorId(event.target.value); setBankPreview(null); setBankApplyKey(null); setBankMessage(null); }}><option value="">不指定</option>{profile.bank_accounts.filter((account) => account.is_active && String(account.account_id) !== accountId).map((account) => <option key={account.account_id} value={account.account_id}>{account.account_no ? `帳號 ${account.account_no}` : `末四碼 ${account.account_last4 ?? '未登錄'}`}</option>)}</select></label>}</div><label className="staff-op-field">備註（選填）<input ref={bankReasonRef} disabled={bankBusy} value={bankReason} maxLength={500} onChange={(event) => { setBankReason(event.target.value); if (bankError) { setBankError(false); setBankMessage(null); } }} /></label><div className="staff-op-actions"><button type="button" className="staff-secondary-btn" disabled={bankBusy} onClick={() => { setAccountId(''); setSuccessorId(''); setBankCode(''); setBranchCode(''); setAccountNo(''); setPrimary(false); setBankReason(''); setBankPreview(null); setBankApplyKey(null); setBankMessage(null); }}>取消變更</button><button type="button" className="staff-primary-btn" aria-describedby={bankSaveGuidanceId} disabled={bankBusy || missingBankFields.length > 0} onClick={() => void applyBank()}>儲存</button></div>{bankPreview?.after && <p>預覽：{bankPreview.after.bank_code}／{bankPreview.after.branch_code}／{previewAccountNo ? `帳號 ${previewAccountNo}` : `末四碼 ${bankPreview.after.account_last4}`}</p>}{bankMessage && <p role={bankError ? "alert" : "status"} className={bankError ? "staff-op-error" : undefined}>{bankMessage}</p>}</div></section></div>;
};
