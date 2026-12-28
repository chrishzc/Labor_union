/**
 * File: StaffPage.tsx
 * Description: 管理月嫂名冊、可調欄距與欄位顯示凍結、資格主檔、不可服務期間與任職狀態。
 */
import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useUnsavedDraft, useUnsavedNavigation } from '../components/UnsavedChanges';
import React, { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import './StaffPage.css';
import { Drawer } from '../components/Drawer';
import {
  RosterColGroup,
  RosterColumnPicker,
  RosterColumnResizer,
  useRosterTableLayout,
  type RosterColumnDefinition,
} from '../components/RosterTableLayout';
import { StaffApplicationsReview } from '../components/StaffApplicationsReview';
import { staffApplicationsClient } from '../api/staff/staff_applications_client';
import { StaffRegistryEditor } from '../components/StaffRegistryEditor';
import { StaffProfileChangeReview } from '../components/StaffProfileChangeReview';
import { StaffWebProfileManagement } from '../components/StaffWebProfileManagement';
import { StaffWebFileManagement } from '../components/StaffWebFileManagement';
import { sessionClient } from '../api/auth/session_client';
import { notifyStaffDirectoryChanged } from '../api/shared/staff_directory_changes';
import { isFresh, isViewAccessDenied, useAdminOperationsViews } from './admin_operations_view_cache';
import { StaffQualificationEditor } from '../components/StaffQualificationEditor';
import {
  loadAllStaffDirectoryPages,
  staffDirectoryClient,
} from '../api/staff_directory/staff_directory_client';
import { StaffDirectoryAbortedError } from '../api/staff_directory/staff_directory_errors';
import { ApiHttpError, isBusinessRejection } from '../api/shared/typed_errors';
import { staffCasePreferenceManualClient } from '../api/staff_case_preferences/staff_case_preferences_client';
import type { StaffCasePreferenceManualSnapshot, StaffCasePreferenceRelations, StaffCasePreferenceOptions } from '../api/staff_case_preferences/staff_case_preferences_schemas';
import { staffAvailabilityClient } from '../api/staff_availability/staff_availability_client';
import {
  StaffAvailabilityAbortedError,
  StaffAvailabilityConflictError,
  StaffAvailabilityUnavailableError,
} from '../api/staff_availability/staff_availability_errors';
import type {
  StaffAvailabilityApplyPayload,
  StaffAvailabilityIntent,
  StaffAvailabilityPreview,
  StaffAvailabilityReceipt,
} from '../api/staff_availability/staff_availability_schemas';
import { staffLifecycleClient } from '../api/staff_lifecycle/staff_lifecycle_client';
import {
  StaffLifecycleAbortedError,
  StaffLifecycleConflictError,
  StaffLifecycleUnavailableError,
} from '../api/staff_lifecycle/staff_lifecycle_errors';
import type {
  StaffLifecycleAction,
  StaffLifecycleApplyPayload,
  StaffLifecycleApplyReceipt,
  StaffLifecyclePreview,
} from '../api/staff_lifecycle/staff_lifecycle_schemas';
import { staffQualificationMasterClient } from '../api/staff/qualification_master_client';
import { staffProfileClient } from '../api/staff_profile/staff_profile_client';
import {
  adaptStaffDirectoryPage,
  compareStaffUnionNumbers,
  staffDisplayLabel,
  type StaffDirectoryCardViewModel,
} from '../adapters/staff/staff_directory_adapter';
import {
  adaptStaffAvailabilityBlocks,
  type StaffAvailabilityBlockViewModel,
} from '../adapters/staff/staff_availability_adapter';
import {
  adaptStaffLifecycleView,
  type StaffLifecycleViewModel,
} from '../adapters/staff/staff_lifecycle_adapter';
import {
  adaptStaffProfile,
  type StaffProfileViewModel,
} from '../adapters/staff/staff_profile_adapter';
import type { StaffProfile } from '../api/staff_profile/staff_profile_schemas';
import type { StaffRosterServiceProfile } from '../api/staff_directory/staff_directory_schemas';

const rosterServiceValue = (profile: StaffRosterServiceProfile | undefined, field: keyof StaffRosterServiceProfile) => {
  if (!profile) return '未載入';
  if (field === 'care_babies') return profile.care_babies === null ? '尚未登錄' : `${profile.care_babies} 位`;
  return profileItemsText(profile[field]);
};

export const extractServiceHours = (items: readonly { value: string; detail: string | null }[] | undefined): string => {
  if (!items || items.length === 0) return '尚未登錄';
  const hours = new Set<string>();
  for (const item of items) {
    const match = item.value.match(/(\d+)小時/);
    if (match) {
      hours.add(`${match[1]}小時`);
    } else if (item.value) {
      hours.add(item.value);
    }
  }
  return hours.size > 0 ? Array.from(hours).join('、') : '尚未登錄';
};

export const extractPreferredStartTimes = (items: readonly { value: string; detail: string | null }[] | undefined): string => {
  if (!items || items.length === 0) return '尚未登錄';
  const times = new Set<string>();
  for (const item of items) {
    const match = item.value.match(/\((\d{2}:\d{2})-/);
    if (match) {
      const [h, m] = match[1].split(':');
      times.add(`${parseInt(h, 10)}:${m}`);
    }
    if (item.detail) {
      const parts = item.detail.split(/[,、，]/).map((s) => s.trim());
      for (const p of parts) {
        if (/^\d{1,2}:\d{2}$/.test(p)) {
          const [dh, dm] = p.split(':');
          times.add(`${parseInt(dh, 10)}:${dm}`);
        }
      }
    }
  }
  return times.size > 0 ? Array.from(times).sort().join('、') : '尚未登錄';
};

type StaffRosterColumnId =
  | 'union_no'
  | 'display_name'
  | 'phone'
  | 'education'
  | keyof StaffRosterServiceProfile
  | 'preferred_start_time'
  | 'registered_at'
  | 'identity_card'
  | 'birthday'
  | 'telephone'
  | 'telephone_extension'
  | 'email'
  | 'city'
  | 'zip_code'
  | 'address'
  | 'emergency_contact_name'
  | 'emergency_contact_phone'
  | 'admin_notes'
  | 'bank_code'
  | 'branch_code'
  | 'account_no'
  | 'is_primary'
  | 'is_active'
  | 'actions';

const staffRosterColumns: readonly RosterColumnDefinition<StaffRosterColumnId>[] = [
  { id: 'union_no', label: '工會編號', group: '基本識別', defaultWidth: 115, minWidth: 90, locked: true, defaultFrozen: true },
  { id: 'display_name', label: '姓名', group: '基本識別', defaultWidth: 115, minWidth: 85 },
  { id: 'phone', label: '電話', group: '基本識別', defaultWidth: 130, minWidth: 100 },
  { id: 'education', label: '學歷', group: '基本識別', defaultWidth: 110, minWidth: 85 },
  { id: 'care_babies', label: '最多照顧寶寶數', group: '接案條件', defaultWidth: 135, minWidth: 100 },
  { id: 'service_regions', label: '可承接區域', group: '接案條件', defaultWidth: 180, minWidth: 110 },
  { id: 'service_time_slots', label: '可承接時段', group: '接案條件', defaultWidth: 130, minWidth: 90 },
  { id: 'preferred_start_time', label: '偏好服務開始時間', group: '接案條件', defaultWidth: 160, minWidth: 110 },
  { id: 'cooking_skills', label: '下廚能力', group: '接案條件', defaultWidth: 150, minWidth: 100 },
  { id: 'transportation', label: '交通方式', group: '接案條件', defaultWidth: 140, minWidth: 100 },
  { id: 'weekly_rest', label: '週間服務／排休', group: '接案條件', defaultWidth: 150, minWidth: 100 },
  { id: 'holiday_availability', label: '特殊節日意願', group: '接案條件', defaultWidth: 160, minWidth: 105 },
  { id: 'baby_types', label: '可承接胎數', group: '接案條件', defaultWidth: 140, minWidth: 100 },
  { id: 'registered_at', label: '登錄日期', group: '主檔個資', defaultWidth: 120, minWidth: 95 },
  { id: 'identity_card', label: '身分證', group: '主檔個資', defaultWidth: 130, minWidth: 105 },
  { id: 'birthday', label: '生日', group: '主檔個資', defaultWidth: 115, minWidth: 95 },
  { id: 'telephone', label: '市話', group: '主檔個資', defaultWidth: 125, minWidth: 95 },
  { id: 'telephone_extension', label: '分機', group: '主檔個資', defaultWidth: 90, minWidth: 70 },
  { id: 'email', label: 'Email', group: '主檔個資', defaultWidth: 190, minWidth: 110 },
  { id: 'city', label: '縣市', group: '主檔個資', defaultWidth: 100, minWidth: 75 },
  { id: 'zip_code', label: '郵遞區號', group: '主檔個資', defaultWidth: 100, minWidth: 80 },
  { id: 'address', label: '地址', group: '主檔個資', defaultWidth: 230, minWidth: 120 },
  { id: 'emergency_contact_name', label: '緊急聯絡人', group: '主檔個資', defaultWidth: 125, minWidth: 95 },
  { id: 'emergency_contact_phone', label: '緊急聯絡電話', group: '主檔個資', defaultWidth: 135, minWidth: 105 },
  { id: 'admin_notes', label: '行政註記', group: '主檔個資', defaultWidth: 200, minWidth: 110 },
  { id: 'bank_code', label: '銀行代碼', group: '銀行帳戶', defaultWidth: 105, minWidth: 85 },
  { id: 'branch_code', label: '分行代碼', group: '銀行帳戶', defaultWidth: 105, minWidth: 85 },
  { id: 'account_no', label: '銀行帳號', group: '銀行帳戶', defaultWidth: 165, minWidth: 110 },
  { id: 'is_primary', label: '主要帳戶', group: '銀行帳戶', defaultWidth: 100, minWidth: 80 },
  { id: 'is_active', label: '帳戶狀態', group: '銀行帳戶', defaultWidth: 100, minWidth: 80 },
  { id: 'actions', label: '操作', group: '操作', defaultWidth: 135, minWidth: 115, locked: true },
];

const renderStaffDataCell = (
  staff: StaffDirectoryCardViewModel,
  colId: Exclude<StaffRosterColumnId, 'actions'>,
): { content: React.ReactNode; title?: string } => {
  switch (colId) {
    case 'union_no': { const text = staff.unionNo ?? '未設定'; return { content: text, title: text }; }
    case 'display_name': return { content: staff.displayName, title: staff.displayName };
    case 'phone': { const text = staff.phone ?? '未登錄'; return { content: text, title: text }; }
    case 'education': return { content: staff.displayEducation, title: staff.displayEducation };
    case 'service_time_slots': {
      const text = extractServiceHours(staff.serviceProfile?.service_time_slots);
      return { content: text, title: text };
    }
    case 'preferred_start_time': {
      const text = extractPreferredStartTimes(staff.serviceProfile?.service_time_slots);
      return { content: text, title: text };
    }
    case 'care_babies':
    case 'service_regions':
    case 'cooking_skills':
    case 'transportation':
    case 'weekly_rest':
    case 'holiday_availability':
    case 'baby_types': {
      const text = rosterServiceValue(staff.serviceProfile, colId);
      return { content: text, title: text };
    }
    case 'registered_at':
    case 'identity_card':
    case 'birthday':
    case 'telephone':
    case 'telephone_extension':
    case 'email':
    case 'city':
    case 'zip_code':
    case 'address':
    case 'emergency_contact_name':
    case 'emergency_contact_phone':
    case 'admin_notes': {
      const text = rosterProfileValue(staff.profile, colId);
      return { content: text, title: text };
    }
    case 'bank_code':
    case 'branch_code':
    case 'account_no':
    case 'is_primary':
    case 'is_active': {
      if (!staff.profile) return { content: '未載入', title: '未載入' };
      if (staff.profile.bank_accounts.length === 0) return { content: '未登錄', title: '未登錄' };
      const lines = staff.profile.bank_accounts.map((account) => {
        const value = colId === 'bank_code' ? (account.bank_code ?? '未登錄')
          : colId === 'branch_code' ? (account.branch_code ?? '未登錄')
          : colId === 'account_no' ? (account.account_no ?? (account.account_last4 ? `末四碼 ${account.account_last4}` : '未登錄'))
          : colId === 'is_primary' ? (account.is_primary ? '是' : '否')
          : (account.is_active ? '有效' : '已停用');
        return <div key={account.account_id} title={value}>{value}</div>;
      });
      return { content: lines };
    }
  }
};
const rosterProfileValue = (profile: StaffProfile | undefined, field: keyof StaffProfile) => {
  if (!profile) return '未載入';
  const value = profile[field];
  return value === null || value === undefined || value === '' ? '未登錄'
    : field === 'registered_at' ? String(value).slice(0, 10) : String(value);
};

type DirectoryState =
  | { status: 'loading'; items: StaffDirectoryCardViewModel[] }
  | { status: 'ready'; items: StaffDirectoryCardViewModel[]; nextCursor: number | null }
  | { status: 'loading-more'; items: StaffDirectoryCardViewModel[]; nextCursor: number }
  | { status: 'error'; items: StaffDirectoryCardViewModel[]; message: string; retryCursor: number | null };
type DirectorySearchState =
  | { status: 'idle'; items: StaffDirectoryCardViewModel[] }
  | { status: 'loading'; items: StaffDirectoryCardViewModel[] }
  | { status: 'ready'; items: StaffDirectoryCardViewModel[] }
  | { status: 'error'; items: StaffDirectoryCardViewModel[]; message: string };
type QueryState<T> =
  | { status: 'idle' }
  | { status: 'loading' }
  | { status: 'ready'; data: T }
  | { status: 'error'; message: string };

type ActionPhase =
  | 'idle'
  | 'editing'
  | 'preview_loading'
  | 'preview_ready'
  | 'apply_pending'
  | 'receipt_received'
  | 'requery_loading'
  | 'observed'
  | 'stale'
  | 'outcome_unknown'
  | 'observation_failed'
  | 'error';

interface ActionState<TPreview, TReceipt, TPayload> {
  phase: ActionPhase;
  preview: TPreview | null;
  receipt: TReceipt | null;
  payload: TPayload | null;
  idempotencyKey: string | null;
  message: string | null;
}

function initialActionState<TPreview, TReceipt, TPayload>(): ActionState<TPreview, TReceipt, TPayload> {
  return { phase: 'idle', preview: null, receipt: null, payload: null, idempotencyKey: null, message: null };
}

let intentSequence = 0;

function nextIntentKey(prefix: string): string {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return `${prefix}-${globalThis.crypto.randomUUID()}`;
  }
  intentSequence += 1;
  return `${prefix}-${intentSequence.toString(36)}`;
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

const availabilityConflictLabels = new Map([
  ['assignment', '正式排班'],
  ['historical_reservation', '歷史服務保留'],
  ['waiting_lock', '待訂金保留檔期'],
  ['buffer', '排班緩衝期'],
  ['unavailability', '既有不可服務期間'],
]);

function availabilityConflictLabel(blocker: string): string {
  const conflict = /^([^:]+):.+:(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})$/.exec(blocker);
  if (!conflict) return '其他檔期';
  const [, kind, start, end] = conflict;
  const label = availabilityConflictLabels.get(kind) ?? '既有檔期';
  if (end === '9999-12-31') return `${label}（${start} 起）`;
  return `${label}（${start === end ? start : `${start} 至 ${end}`}）`;
}

const MANUAL_RELATION_KEYS = ['service_regions', 'service_periods', 'cooking_skills', 'holiday_availability', 'rest_schedule', 'baby_types'] as const;
const PREFERENCE_RELATION_KEYS = ['service_regions', 'rest_schedule'] as const;
const IMPORTED_SERVICE_KEYS = ['service_periods', 'cooking_skills', 'holiday_availability', 'baby_types'] as const;
const MANUAL_RELATION_LABELS: Record<typeof MANUAL_RELATION_KEYS[number], string> = {
  service_regions: '可承接區域', service_periods: '可承接時段', cooking_skills: '下廚能力',
  holiday_availability: '特殊節日意願', rest_schedule: '週間服務', baby_types: '可承接胎數／型態',
};
type ManualRelationKey = typeof MANUAL_RELATION_KEYS[number];
const EMPTY_MANUAL_RELATIONS: StaffCasePreferenceRelations = {
  service_regions: [], service_periods: [], cooking_skills: [],
  holiday_availability: [], rest_schedule: [], baby_types: [],
};

export function updateManualDraftRow(current: StaffCasePreferenceRelations, key: ManualRelationKey, index: number, field: 'value' | 'detail', value: string): StaffCasePreferenceRelations {
  const rows = current[key].map((item, rowIndex) => rowIndex === index ? { ...item, [field]: field === 'detail' ? (value || null) : value } : item);
  return { ...current, [key]: rows };
}

export function appendManualDraftRow(current: StaffCasePreferenceRelations, key: ManualRelationKey): StaffCasePreferenceRelations {
  return { ...current, [key]: [...current[key], { value: '', detail: null }] };
}

function requestRelations(draft: StaffCasePreferenceRelations): StaffCasePreferenceRelations {
  // The existing six-relation writer receives every untouched imported fact.
  return { ...draft, ...Object.fromEntries(PREFERENCE_RELATION_KEYS.map(key => [key,
    draft[key].filter(item => item.value.trim()).map(item => ({ value: item.value.trim(), detail: item.detail })),
  ])) };
}

function displayRelations(values: readonly { value: string; detail: string | null }[]): string {
  return values.map((item) => item.detail ? item.value + '（' + item.detail + '）' : item.value).join('、') || '尚未登錄';
}

export function StaffCasePreferenceManualPreview({ preview }: { preview: StaffCasePreferenceManualSnapshot }) {
  return <div data-testid="staff-case-preference-manual-preview">
    <h4>服務偏好變更預覽</h4>
    {PREFERENCE_RELATION_KEYS.map((key) => <div key={key}>
      <span>{MANUAL_RELATION_LABELS[key]}（變更前）: {displayRelations(preview.before[key])}</span>
      {' '}
      <span>{MANUAL_RELATION_LABELS[key]}（變更後）: {displayRelations(preview.after[key])}</span>
    </div>)}
  </div>;
}

export function StaffCasePreferenceManualEditor({ staffId, surfaceId = 'staff.drawer.case-preference-manual', onUpdated, directEditing = false, qualificationEditor }: { staffId: number; surfaceId?: string; onUpdated?: () => void | Promise<void>; directEditing?: boolean; qualificationEditor?: React.ReactElement }) {
  const saveGuidanceId = useId();
  const [snapshot, setSnapshot] = useState<StaffCasePreferenceManualSnapshot | null>(null);
  const [draft, setDraft] = useState<StaffCasePreferenceRelations>(() => EMPTY_MANUAL_RELATIONS);
  const [preview, setPreview] = useState<StaffCasePreferenceManualSnapshot | null>(null);
  const [reason, setReason] = useState('');
  const [status, setStatus] = useState('');
  const [statusError, setStatusError] = useState(false);
  const [options, setOptions] = useState<StaffCasePreferenceOptions | null>(null);
  const [phase, setPhase] = useState<'loading' | 'ready' | 'editing' | 'previewing' | 'preview_ready' | 'applying' | 'error'>('loading');
  const [applying, setApplying] = useState(false);
  const [reloadDiscardRequired, setReloadDiscardRequired] = useState(false);
  const loadEpoch = useRef(0);
  const applyInFlightRef = useRef<symbol | null>(null);
  const applyIntentRef = useRef<{ identity: string; key: string } | null>(null);
  const requestControllerRef = useRef<AbortController | null>(null);
  const load = useCallback(async () => {
    const epoch = ++loadEpoch.current;
    requestControllerRef.current?.abort();
    const controller = new AbortController();
    requestControllerRef.current = controller;
    setPhase('loading');
    setReloadDiscardRequired(false);
    setStatusError(false);
    setSnapshot(null);
    setPreview(null);
    setReason('');
    setStatus('');
    try {
      const [next, choices] = await Promise.all([
        staffCasePreferenceManualClient.query(staffId, { signal: controller.signal }),
        staffCasePreferenceManualClient.queryOptions({ signal: controller.signal }),
      ]);
      if (epoch !== loadEpoch.current) return false;
      setSnapshot(next);
      setDraft(next.after);
      setOptions(choices);
      setPhase(directEditing ? 'editing' : 'ready');
      return true;
    } catch (error) {
      if (epoch === loadEpoch.current) {
        setPhase('error');
        setStatusError(true);
        setStatus(error instanceof Error ? error.message : '服務偏好載入失敗。');
      }
      return false;
    }
  }, [staffId, directEditing]);
  const reloadPreferenceConflict = async (discard = false) => {
    if (!snapshot) { await load(); return; }
    const epoch = ++loadEpoch.current;
    requestControllerRef.current?.abort();
    const controller = new AbortController();
    requestControllerRef.current = controller;
    setApplying(true);
    try {
      const [next, choices] = await Promise.all([
        staffCasePreferenceManualClient.query(staffId, { signal: controller.signal }),
        staffCasePreferenceManualClient.queryOptions({ signal: controller.signal }),
      ]);
      if (epoch !== loadEpoch.current) return;
      const unchanged = JSON.stringify(next.after) === JSON.stringify(snapshot.after);
      if (!unchanged && !discard) {
        setReloadDiscardRequired(true);
        setStatus('最新服務偏好已變更，重新載入會清除未儲存輸入。');
        return;
      }
      setReloadDiscardRequired(false);
      if (!unchanged) { setDraft(next.after); setReason(''); }
      applyIntentRef.current = null;
      setSnapshot(next);
      setOptions(choices);
      setPreview(null);
      setStatusError(false);
      setStatus(unchanged ? '已重新載入，原輸入已保留。' : '已重新載入最新服務偏好。');
      setPhase(directEditing ? 'editing' : 'ready');
    } catch {
      if (epoch === loadEpoch.current) setStatus('重新載入失敗，原輸入仍保留，請再試。');
    } finally {
      if (epoch === loadEpoch.current) setApplying(false);
    }
  };
  useEffect(() => {
    applyIntentRef.current = null;
    applyInFlightRef.current = null;
    setApplying(false);
    void load();
    return () => {
      applyInFlightRef.current = null;
      applyIntentRef.current = null;
      loadEpoch.current += 1;
      requestControllerRef.current?.abort();
      requestControllerRef.current = null;
    };
  }, [load]);
  const doApply = async () => {
    if (applyInFlightRef.current || !snapshot || !['editing', 'preview_ready'].includes(phase)) return;
    if (PREFERENCE_RELATION_KEYS.some(key => draft[key].some(item => !item.value.trim()))) { setStatusError(true); setStatus('請選擇新增條件，或移除尚未選擇的項目。'); return; }
    const flight = Symbol();
    applyInFlightRef.current = flight;
    const relations = requestRelations(draft);
    const trimmedReason = reason.trim();
    const identity = JSON.stringify([staffId, snapshot.snapshot_fingerprint, relations, trimmedReason]);
    const intent = applyIntentRef.current?.identity === identity
      ? applyIntentRef.current
      : { identity, key: nextIntentKey('staff-case-preference-manual') };
    applyIntentRef.current = intent;
    setStatusError(false);
    const epoch = loadEpoch.current;
    requestControllerRef.current?.abort();
    const controller = new AbortController();
    requestControllerRef.current = controller;
    setPhase('applying');
    setApplying(true);
    setStatus('');
    try {
      const approved = preview ?? await staffCasePreferenceManualClient.preview(staffId, relations, { signal: controller.signal });
      if (epoch !== loadEpoch.current) return;
      setPreview(approved);
      await staffCasePreferenceManualClient.apply(staffId, {
        ...relations,
        expected_snapshot_fingerprint: snapshot.snapshot_fingerprint,
        preview_fingerprint: approved.preview_fingerprint!,
        reason: trimmedReason,
      }, { idempotencyKey: intent.key, signal: controller.signal });
      if (epoch !== loadEpoch.current) return;
      applyIntentRef.current = null;
      if (await load() && applyInFlightRef.current === flight) { setStatus('服務偏好已儲存。'); await onUpdated?.(); }
    } catch (error) {
      if (epoch === loadEpoch.current) {
        const rejected = error instanceof ApiHttpError && !error.retryable
          && [400, 401, 403, 404, 409, 422].includes(error.status)
          && (!error.typedError || isBusinessRejection(error.status, error.typedError.category));
        if (rejected) {
          applyIntentRef.current = null;
          setPreview(null);
        }
        const stale = rejected && ['staff_case_preference_stale_snapshot', 'staff_case_preference_stale_preview'].includes(error.code);
        setPhase(stale ? 'error' : 'editing');
        setStatusError(true);
        setStatus(error instanceof Error ? error.message : '儲存結果尚未確認，請重新查詢。');
      }
    } finally {
      if (applyInFlightRef.current === flight) { applyInFlightRef.current = null; setApplying(false); }
    }
  };
  const editing = ['editing', 'previewing', 'preview_ready', 'applying'].includes(phase);
  const locked = phase === 'loading' || phase === 'previewing' || applying;
  const editRow = (key: ManualRelationKey, index: number, field: 'value' | 'detail', value: string) => {
    applyIntentRef.current = null;
    setPreview(null); setStatus(''); setPhase('editing');
    setDraft(current => { const next = updateManualDraftRow(current, key, index, field, value); if (field === 'value' && value !== current[key][index].value) next[key][index].detail = null; return next; });
  };
  const preferenceSummary = (values: readonly { value: string; detail: string | null }[]) =>
    values.map((item) => item.value ? (item.detail ? `${item.value}（${item.detail}）` : item.value) : '尚未選擇條件').join('、') || '尚未登錄';
  useUnsavedDraft(
    '服務偏好',
    {
      ...Object.fromEntries(PREFERENCE_RELATION_KEYS.map((key) => [MANUAL_RELATION_LABELS[key], preferenceSummary(draft[key])])),
      '備註': reason,
    },
    {
      enabled: !!snapshot,
      baseline: snapshot ? {
        ...Object.fromEntries(PREFERENCE_RELATION_KEYS.map((key) => [MANUAL_RELATION_LABELS[key], preferenceSummary(snapshot.after[key])])),
        '備註': '',
      } : null,
      busy: phase === 'previewing' || applying,
    },
  );

  const importedInformation = <section className="staff-imported-service-information" aria-label="匯入服務資訊">
    <h4>匯入服務資訊</h4>
    <p>原登錄內容保留，供查閱，不列入配對條件。</p>
    {snapshot ? <dl className="staff-imported-service-grid">{IMPORTED_SERVICE_KEYS.map(key => <div key={key}>
      <dt>{MANUAL_RELATION_LABELS[key]}</dt><dd>{displayRelations(snapshot.after[key])}</dd>
    </div>)}
    <div>
      <dt>偏好服務開始時間</dt>
      <dd>{extractPreferredStartTimes(snapshot.after.service_periods)}</dd>
    </div></dl> : <p>{phase === 'loading' ? '正在載入匯入服務資訊…' : '無法載入匯入的服務資料，請重新查詢。'}</p>}
  </section>;

  return <>
    {!qualificationEditor && <section aria-label="專業資格與服務資料"><h3>專業資格與服務資料</h3>{importedInformation}</section>}
    <section className={qualificationEditor && 'staff-holiday-op-card staff-service-preferences'} data-surface-id={surfaceId} aria-label="服務偏好">
      <h3 className="staff-op-title">服務偏好</h3>
      {qualificationEditor}
      <p>配對池顯示可承接區域與週間服務的符合狀態及月嫂登錄值，不因偏好排除人選。</p>
      {phase === 'loading' && <p role="status">正在載入服務偏好…</p>}
      {phase === 'ready' && snapshot && <button type="button" className="staff-next-btn" onClick={() => { setDraft(snapshot.after); setStatus(''); setPhase('editing'); }}>編輯服務偏好</button>}
      {snapshot && options && <div className="staff-qual-grid staff-preference-grid">
        {PREFERENCE_RELATION_KEYS.map(key => <div key={key} className="staff-qual-card" role="group" aria-label={MANUAL_RELATION_LABELS[key]}>
          <h4>{MANUAL_RELATION_LABELS[key]}</h4>
          {!editing ? <p>{displayRelations(snapshot.after[key])}</p> : <>
            {draft[key].length === 0 && <p className="staff-manual-empty">尚未設定條件</p>}
            {draft[key].map((item, index) => <div className="staff-manual-condition" key={index}>
              <div className="staff-manual-condition-main">
                <select aria-label={MANUAL_RELATION_LABELS[key] + '值' + (index + 1)} disabled={locked} value={item.value} onChange={event => editRow(key, index, 'value', event.target.value)}>
                  <option value="">請選擇條件</option>
                  {item.value && !options[key].includes(item.value) && <option value={item.value}>既有值：{item.value}</option>}
                  {options[key].map(value => <option key={value} value={value} disabled={draft[key].some((row, rowIndex) => rowIndex !== index && row.value === value)}>{value}</option>)}
                </select>
                <button type="button" className="staff-secondary-btn" disabled={locked} aria-label={`移除${MANUAL_RELATION_LABELS[key]}第${index + 1}項`} onClick={() => { applyIntentRef.current = null; setPreview(null); setStatus(''); setPhase('editing'); setDraft(current => ({ ...current, [key]: current[key].filter((_, rowIndex) => rowIndex !== index) })); }}>移除</button>
              </div>
              {item.detail && <small className="staff-source-note">來源資料：{item.detail}</small>}
            </div>)}
            <button type="button" className="staff-secondary-btn" aria-label={`新增${MANUAL_RELATION_LABELS[key]}條件`} disabled={locked || draft[key].some(item => !item.value) || options[key].every(value => draft[key].some(item => item.value === value))} onClick={() => { applyIntentRef.current = null; setPreview(null); setStatus(''); setPhase('editing'); setDraft(current => appendManualDraftRow(current, key)); }}>＋ 新增條件</button>
          </>}
        </div>)}
      </div>}
      {editing && <label className="staff-op-field">備註（選填）<input aria-label="接案條件備註（選填）" placeholder="有需要補充的內容再填寫" disabled={locked} value={reason} onChange={event => { if (event.target.value.trim() !== reason.trim()) applyIntentRef.current = null; setReason(event.target.value); if (statusError) { setStatusError(false); setStatus(''); } }} /></label>}
      {editing && <p id={saveGuidanceId} className="staff-op-hint">{locked ? '正在處理，請稍候。' : '可直接儲存；備註可留白。'}</p>}
      <div className="staff-op-actions">
        {editing && <button type="button" className="staff-secondary-btn" disabled={locked} onClick={() => { applyIntentRef.current = null; if (snapshot) setDraft(snapshot.after); setPreview(null); setReason(''); setStatus('已取消變更。'); setStatusError(false); setPhase(directEditing ? 'editing' : 'ready'); }}>取消變更</button>}
        {editing && <button type="button" className="staff-primary-btn" aria-describedby={saveGuidanceId} disabled={locked} onClick={() => void doApply()}>儲存服務偏好</button>}

      </div>
      {preview && <StaffCasePreferenceManualPreview preview={preview} />}
      {status && <div role={statusError ? 'alert' : 'status'} className={statusError ? `staff-op-error ${phase === 'error' ? 'inline-alert-row' : ''}` : undefined}>
        <span>{status}</span>{phase === 'error' && snapshot && !reloadDiscardRequired && <span>重新載入若發現服務偏好已被修改，須先確認是否放棄原輸入。</span>}
        {phase === 'error' && (reloadDiscardRequired ? <>
          <button type="button" className="staff-secondary-btn" disabled={applying} onClick={() => { setReloadDiscardRequired(false); setStatus('已取消重新載入，原輸入仍保留；請重新查詢後再儲存。'); }}>保留原輸入</button>
          <button type="button" className="staff-primary-btn" disabled={applying} onClick={() => void reloadPreferenceConflict(true)}>放棄變更並重新載入</button>
        </> : <button type="button" className="staff-secondary-btn" disabled={applying} onClick={() => void reloadPreferenceConflict()}>重新查詢</button>)}
      </div>}
      {qualificationEditor && importedInformation}
    </section>
  </>;
}

function todayIsoDate(): string {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Taipei',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date());
  const value = (type: Intl.DateTimeFormatPartTypes) => parts.find((part) => part.type === type)?.value ?? '';
  return `${value('year')}-${value('month')}-${value('day')}`;
}

function profileItemsText(items: ReadonlyArray<{ value: string; detail: string | null }>): string {
  if (items.length === 0) return '尚未登錄';
  return items.map((item) => item.detail ? `${item.value}（${item.detail}）` : item.value).join('、');
}

function isAvailabilityOutcomeUnknown(error: unknown): boolean {
  return error instanceof StaffAvailabilityUnavailableError && error.retryable;
}

function isLifecycleOutcomeUnknown(error: unknown): boolean {
  return error instanceof StaffLifecycleUnavailableError && error.retryable;
}

function actionLocksNavigation(phase: ActionPhase): boolean {
  return phase === 'apply_pending'
    || phase === 'receipt_received'
    || phase === 'requery_loading'
    || phase === 'outcome_unknown';
}

function isEligibleEndPauseBlock(
  block: StaffAvailabilityBlockViewModel,
  staffId: number | null
): boolean {
  return staffId !== null
    && block.staffId === staffId
    && block.kind === 'paused_service'
    && block.status === 'effective'
    && block.endDate === null;
}

type StaffRosterTab = 'active' | 'retired' | 'web' | 'applications';

const StaffRosterPage: React.FC = () => {
  const views = useAdminOperationsViews();
  const [searchQuery, setSearchQuery] = useState(() => views.staff.selection.search);
  const [directory, setDirectory] = useState<DirectoryState>(() => {
    const cached = views.staff.directory.read(views.staff.selection.lifecycle);
    return isFresh(cached)
      ? { status: 'ready', items: cached!.data, nextCursor: null }
      : { status: 'loading', items: [] };
  });
  const [rosterLifecycle, setRosterLifecycle] = useState<'active' | 'retired'>(() => views.staff.selection.lifecycle);
  const canReviewStaff = sessionClient.getUser()?.capabilities.includes('data_browser.write') === true;
  const [specialTab, setSpecialTab] = useState<'applications' | 'web' | null>(() => {
    const tab = staffHashQuery().get('tab');
    return tab === 'web' || (tab === 'applications' && canReviewStaff) ? tab : null;
  });
  const [applicationId, setApplicationId] = useState(() => staffHashQuery().get('id'));
  const [pendingApplicationCount, setPendingApplicationCount] = useState<number | null>(null);
  const [exportingRoster, setExportingRoster] = useState(false);
  const [rosterExportMessage, setRosterExportMessage] = useState<string | null>(null);
  const [rosterExportError, setRosterExportError] = useState<string | null>(null);
  const showWebProfiles = specialTab === 'web';
  const showApplications = canReviewStaff && specialTab === 'applications';
  useEffect(() => {
    if (!canReviewStaff || showApplications) return;
    const controller = new AbortController();
    void staffApplicationsClient.list('pending', controller.signal).then(page => {
      if (!controller.signal.aborted) setPendingApplicationCount(page.pending_count);
    }, () => {
      if (!controller.signal.aborted) setPendingApplicationCount(null);
    });
    return () => controller.abort();
  }, [canReviewStaff, showApplications]);
  const rosterTabsId = useId();
  const staffTableRef = useRef<HTMLTableElement>(null);
  const staffTableLayout = useRosterTableLayout({
    columns: staffRosterColumns,
    storageKey: 'lu.roster.layout.staff.v1',
  });
  const [directorySearch, setDirectorySearch] = useState<DirectorySearchState>({ status: 'idle', items: [] });
  const [selectedStaff, setSelectedStaff] = useState<StaffDirectoryCardViewModel | null>(null);
  const drawerStaffId = selectedStaff?.id ?? null;
  const [openAtStatus, setOpenAtStatus] = useState(false);
  const statusSectionRef = useRef<HTMLElement>(null);
  const [selectedStaffId, setSelectedStaffId] = useState<number | null>(null);
  const [availability, setAvailability] = useState<QueryState<StaffAvailabilityBlockViewModel[]>>({ status: 'idle' });
  const [availabilityKind, setAvailabilityKind] = useState<'create_long_leave' | 'create_pause'>('create_long_leave');
  const [showAvailabilityForm, setShowAvailabilityForm] = useState(false);
  const [availabilityStart, setAvailabilityStart] = useState(todayIsoDate);
  const [availabilityEnd, setAvailabilityEnd] = useState(todayIsoDate);
  const [availabilityReason, setAvailabilityReason] = useState('');
  const [cancelReason, setCancelReason] = useState('');
  const [endPauseBlockId, setEndPauseBlockId] = useState<number | null>(null);
  const [endPauseResumeDate, setEndPauseResumeDate] = useState('');
  const [endPauseReason, setEndPauseReason] = useState('');
  const [availabilityAction, setAvailabilityAction] = useState<ActionState<StaffAvailabilityPreview, StaffAvailabilityReceipt, StaffAvailabilityApplyPayload>>(initialActionState);
  const [lifecycle, setLifecycle] = useState<QueryState<StaffLifecycleViewModel>>({ status: 'idle' });
  const [profile, setProfile] = useState<QueryState<StaffProfileViewModel>>({ status: 'idle' });
  const [lifecycleEffectiveAt, setLifecycleEffectiveAt] = useState('');
  const [lifecycleReasonCode, setLifecycleReasonCode] = useState('');
  const [lifecycleAction, setLifecycleAction] = useState<ActionState<StaffLifecyclePreview, StaffLifecycleApplyReceipt, StaffLifecycleApplyPayload> & { action: StaffLifecycleAction | null }>({
    ...initialActionState<StaffLifecyclePreview, StaffLifecycleApplyReceipt, StaffLifecycleApplyPayload>(),
    action: null,
  });
  const [showLifecycleForm, setShowLifecycleForm] = useState(false);
  const [sliceRetryGeneration, setSliceRetryGeneration] = useState(0);
  const mountedRef = useRef(false);
  const requestGenerationRef = useRef(0);
  const activeControllerRef = useRef<AbortController | null>(null);
  const searchGenerationRef = useRef(0);
  const searchControllerRef = useRef<AbortController | null>(null);
  const sliceGenerationRef = useRef(0);
  const sliceControllerRef = useRef<AbortController | null>(null);
  const availabilityQueryGenerationRef = useRef(0);
  const availabilityQueryControllerRef = useRef<AbortController | null>(null);

  const invalidateSlice = () => {
    sliceGenerationRef.current += 1;
    sliceControllerRef.current?.abort();
  };

  const beginSliceRequest = (): { generation: number; controller: AbortController } => {
    const generation = sliceGenerationRef.current + 1;
    sliceGenerationRef.current = generation;
    sliceControllerRef.current?.abort();
    const controller = new AbortController();
    sliceControllerRef.current = controller;
    return { generation, controller };
  };

  const isCurrentSlice = (generation: number, signal?: AbortSignal): boolean => (
    mountedRef.current
    && generation === sliceGenerationRef.current
    && signal?.aborted !== true
  );

  const beginAvailabilityQuery = (): { generation: number; controller: AbortController } => {
    const generation = availabilityQueryGenerationRef.current + 1;
    availabilityQueryGenerationRef.current = generation;
    availabilityQueryControllerRef.current?.abort();
    const controller = new AbortController();
    availabilityQueryControllerRef.current = controller;
    return { generation, controller };
  };

  const isCurrentAvailabilityQuery = (generation: number, signal: AbortSignal): boolean => (
    mountedRef.current
    && generation === availabilityQueryGenerationRef.current
    && !signal.aborted
  );

  useEffect(() => {
    views.staff.selection.search = searchQuery;
    views.staff.selection.lifecycle = rosterLifecycle;
  }, [views, searchQuery, rosterLifecycle]);

  const previousRosterLifecycle = useRef(rosterLifecycle);
  useLayoutEffect(() => {
    if (previousRosterLifecycle.current === rosterLifecycle) return;
    previousRosterLifecycle.current = rosterLifecycle;
    requestGenerationRef.current += 1;
    searchGenerationRef.current += 1;
    activeControllerRef.current?.abort();
    searchControllerRef.current?.abort();
    setDirectory({ status: 'loading', items: [] });
    setDirectorySearch({ status: 'idle', items: [] });
  }, [rosterLifecycle]);

  const loadInitialDirectory = useCallback(async () => {
    const cached = views.staff.directory.read(rosterLifecycle);
    if (isFresh(cached)) {
      setDirectory({ status: 'ready', items: cached!.data, nextCursor: null });
      return;
    }
    activeControllerRef.current?.abort();
    const generation = requestGenerationRef.current + 1;
    requestGenerationRef.current = generation;
    const controller = new AbortController();
    activeControllerRef.current = controller;
    const cacheRevision = views.staff.directory.revision;
    const collected: StaffDirectoryCardViewModel[] = [];
    setDirectory({ status: 'loading', items: [] });
    try {
      await loadAllStaffDirectoryPages(
        staffDirectoryClient.queryPage.bind(staffDirectoryClient),
        { pageSize: 200, includeProfile: true, lifecycleState: rosterLifecycle },
        { signal: controller.signal },
        response => {
          if (!mountedRef.current || generation !== requestGenerationRef.current) return;
          const page = adaptStaffDirectoryPage(response);
          collected.push(...page.items);
          if (page.nextCursor === null) {
            views.staff.directory.write(rosterLifecycle, [...collected], cacheRevision);
          }
          setDirectory(current => {
            const items = [...current.items, ...page.items];
            return page.nextCursor === null
              ? { status: 'ready', items, nextCursor: null }
              : { status: 'loading', items };
          });
        },
      );
    } catch (error) {
      if (
        error instanceof StaffDirectoryAbortedError ||
        !mountedRef.current ||
        generation !== requestGenerationRef.current
      ) return;
      if (isViewAccessDenied(error)) {
        views.staff.directory.forget(rosterLifecycle);
        views.reset();
      }
      setDirectory({
        status: 'error',
        items: [],
        message: error instanceof Error ? error.message : '服務人員名冊載入失敗。',
        retryCursor: null,
      });
    }
  }, [rosterLifecycle, views]);
  const refreshApprovedStaff = useCallback(() => {
    views.invalidateStaff();
    notifyStaffDirectoryChanged();
    void loadInitialDirectory();
  }, [loadInitialDirectory, views]);

  useEffect(() => {
    mountedRef.current = true;
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) void loadInitialDirectory();
    });
    return () => {
      cancelled = true;
      mountedRef.current = false;
      sliceGenerationRef.current += 1;
      sliceControllerRef.current?.abort();
      availabilityQueryGenerationRef.current += 1;
      availabilityQueryControllerRef.current?.abort();
      searchGenerationRef.current += 1;
      searchControllerRef.current?.abort();
      queueMicrotask(() => {
        if (!mountedRef.current) {
          requestGenerationRef.current += 1;
          activeControllerRef.current?.abort();
          staffDirectoryClient.resetPagination();
        }
      });
    };
  }, [loadInitialDirectory]);

  useEffect(() => {
    const query = searchQuery.trim();
    const generation = searchGenerationRef.current + 1;
    searchGenerationRef.current = generation;
    searchControllerRef.current?.abort();
    if (!query) {
      setDirectorySearch({ status: 'idle', items: [] });
      return undefined;
    }

    const controller = new AbortController();
    searchControllerRef.current = controller;
    setDirectorySearch((current) => ({ status: 'loading', items: current.items }));
    const timer = window.setTimeout(() => {
      void loadAllStaffDirectoryPages(
        staffDirectoryClient.queryPage.bind(staffDirectoryClient),
        { pageSize: 200, includeProfile: true, lifecycleState: rosterLifecycle },
        { signal: controller.signal },
      ).then((page) => {
        if (!mountedRef.current || controller.signal.aborted || generation !== searchGenerationRef.current) return;
        setDirectorySearch({ status: 'ready', items: adaptStaffDirectoryPage(page).items });
      }).catch((error: unknown) => {
        if (error instanceof StaffDirectoryAbortedError || !mountedRef.current || controller.signal.aborted || generation !== searchGenerationRef.current) return;
        setDirectorySearch({ status: 'error', items: [], message: error instanceof Error ? error.message : '服務人員搜尋失敗。' });
      });
    }, 250);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [searchQuery, rosterLifecycle]);

  const refreshProfile = async (staffId: number, generation: number, signal?: AbortSignal): Promise<void> => {
    const value = await staffProfileClient.query(staffId, { signal });
    if (!isCurrentSlice(generation, signal)) throw new Error('月嫂資料已切換，請重新確認。');
    setProfile({ status: 'ready', data: adaptStaffProfile(value) });
    const refreshed = adaptStaffDirectoryPage({ items: [{
      id: value.staff_id, union_no: value.union_no ?? null, name: value.name,
      phone: value.phone, education: value.education, profile: value,
    }], next_cursor: null }).items[0];
    setDirectory((current) => ({ ...current, items: current.items.map((staff) => staff.id === refreshed.id ? { ...staff, ...refreshed } : staff) }));
    views.invalidateStaff();
    notifyStaffDirectoryChanged(staffId);
    setDirectorySearch((current) => ({ ...current, items: current.items.map((staff) => staff.id === refreshed.id ? { ...staff, ...refreshed } : staff) }));
    setSelectedStaff((current) => current?.id === refreshed.id ? { ...current, ...refreshed } : current);
  };

  useEffect(() => {
    const { generation, controller } = beginSliceRequest();
    setAvailability({ status: 'idle' });
    setAvailabilityAction(initialActionState());
    setEndPauseBlockId(null);
    setEndPauseResumeDate('');
    setEndPauseReason('');
    setLifecycle({ status: 'idle' });
    setProfile({ status: 'idle' });
    setLifecycleAction({ ...initialActionState(), action: null });
    if (selectedStaffId === null) return;

    const currentStaffId = selectedStaffId;

      setProfile({ status: 'loading' });
      void refreshProfile(currentStaffId, generation, controller.signal).catch((error: unknown) => {
        if (!isCurrentSlice(generation, controller.signal)) return;
        setProfile({ status: 'error', message: errorMessage(error, '個人與聯絡資料載入失敗。') });
      });
      setLifecycle({ status: 'loading' });
      void staffLifecycleClient.query(currentStaffId, { signal: controller.signal }).then((view) => {
        if (isCurrentSlice(generation, controller.signal)) {
          setLifecycle({ status: 'ready', data: adaptStaffLifecycleView(view) });
        }
      }).catch((error: unknown) => {
        if (error instanceof StaffLifecycleAbortedError || !isCurrentSlice(generation, controller.signal)) return;
        setLifecycle({ status: 'error', message: error instanceof Error ? error.message : '任職狀態載入失敗。' });
      });
      void staffQualificationMasterClient.query(currentStaffId, todayIsoDate(), { signal: controller.signal }).then((master) => {
        if (isCurrentSlice(generation, controller.signal)) {
          const serviceProfile: StaffRosterServiceProfile = {
            ...master.service_profile,
            cooking_skills: (master.sections.find(section => section.kind === 'cooking')?.items ?? [])
              .filter(item => typeof item.value === 'string')
              .map(item => ({ value: String(item.value), detail: item.detail })),
          };
          const refreshService = (staff: StaffDirectoryCardViewModel) => staff.id === currentStaffId ? { ...staff, serviceProfile } : staff;
          setDirectory(current => ({ ...current, items: current.items.map(refreshService) }));
          setDirectorySearch(current => ({ ...current, items: current.items.map(refreshService) }));
          setSelectedStaff(current => current ? refreshService(current) : current);
        }
      }).catch(() => {
        // The roster keeps its last known service profile when this refresh fails.
      });
    return () => controller.abort();
  }, [selectedStaffId, sliceRetryGeneration]);

  useEffect(() => {
    if (selectedStaffId !== null && drawerStaffId === selectedStaffId) {
      const { generation, controller } = beginAvailabilityQuery();
      setAvailability({ status: 'loading' });
      staffAvailabilityClient
        .getAllBlocks(selectedStaffId, { signal: controller.signal })
        .then((blocks) => {
          if (isCurrentAvailabilityQuery(generation, controller.signal)) {
            setAvailability({ status: 'ready', data: adaptStaffAvailabilityBlocks(blocks) });
          }
        })
        .catch((error: unknown) => {
          if (isCurrentAvailabilityQuery(generation, controller.signal)) {
            setAvailability({
              status: 'error',
              message: error instanceof Error ? error.message : '不可服務期間載入失敗。',
            });
          }
        });
      return () => controller.abort();
    }
  }, [selectedStaffId, drawerStaffId]);

  const queryAvailability = async () => {
    if (selectedStaffId === null) return;
    const currentStaffId = selectedStaffId;
    const { generation, controller } = beginAvailabilityQuery();
    setAvailability({ status: 'loading' });
    try {
      const blocks = await staffAvailabilityClient.getAllBlocks(currentStaffId, { signal: controller.signal });
      if (isCurrentAvailabilityQuery(generation, controller.signal)) {
        setAvailability({ status: 'ready', data: adaptStaffAvailabilityBlocks(blocks) });
        setAvailabilityAction(initialActionState());
        if (availabilityAction.phase !== 'stale') setEndPauseBlockId(null);
      }
    } catch (error) {
      if (error instanceof StaffAvailabilityAbortedError || !isCurrentAvailabilityQuery(generation, controller.signal)) return;
      setAvailability({ status: 'error', message: error instanceof Error ? error.message : '不可服務期間載入失敗。' });
    }
  };

  const requeryAvailability = async (
    staffId: number,
    signal?: AbortSignal,
    generation?: number
  ): Promise<StaffAvailabilityBlockViewModel[] | null> => {
    const blocks = await staffAvailabilityClient.getAllBlocks(staffId, { signal });
    if (generation !== undefined && !isCurrentSlice(generation, signal)) return null;
    if (!mountedRef.current || signal?.aborted === true) return null;
    const adapted = adaptStaffAvailabilityBlocks(blocks);
    setAvailability({ status: 'ready', data: adapted });
    return adapted;
  };

  const previewAvailability = async (intent: StaffAvailabilityIntent) => {
    if (selectedStaffId === null) return;
    const { generation, controller } = beginSliceRequest();
    setAvailabilityAction((current) => ({ ...current, phase: 'preview_loading', payload: null, idempotencyKey: null, message: null }));
    try {
      const preview = await staffAvailabilityClient.previewChange(selectedStaffId, intent, { signal: controller.signal });
      if (!isCurrentSlice(generation, controller.signal)) return;
      const endPauseTarget = preview.target_block;
      const invalidEndPausePreview = intent.action === 'end_pause' && (
        preview.action !== 'end_pause'
        || preview.staff_id !== selectedStaffId
        || endPauseTarget === null
        || endPauseTarget.block_id !== intent.block_id
        || endPauseTarget.staff_id !== selectedStaffId
        || endPauseTarget.kind !== 'paused_service'
        || endPauseTarget.status !== 'effective'
        || endPauseTarget.end_date !== null
      );
      if (!preview.can_apply || preview.blockers.length > 0 || invalidEndPausePreview) {
        setAvailabilityAction({
          ...initialActionState(),
          phase: 'error',
          message: invalidEndPausePreview
            ? '預覽結果中沒有同一筆可結束的暫停接案期間。'
            : preview.blockers.length > 0
              ? `所選期間與${[...new Set(preview.blockers.map(availabilityConflictLabel))].join('、')}衝突。請在「排班日曆與調度」核對檔期，或在這裡調整日期後再儲存。`
              : '這筆變更暫時無法儲存。請重新開啟月嫂詳情，在「接案狀態管理」核對目前紀錄。',
        });
        return;
      }
      const payload: StaffAvailabilityApplyPayload = {
        ...intent,
        expected_version: preview.source_version,
        preview_fingerprint: preview.preview_fingerprint,
      };
      const prepared = { phase: 'preview_ready' as const, preview, receipt: null, payload, idempotencyKey: null, message: null };
      setAvailabilityAction(prepared);
      await submitAvailability(false, prepared);
    } catch (error) {
      if (error instanceof StaffAvailabilityAbortedError || !isCurrentSlice(generation, controller.signal)) return;
      setAvailabilityAction({ ...initialActionState(), phase: error instanceof StaffAvailabilityConflictError ? 'stale' : 'error', message: errorMessage(error, '不可服務期間預覽失敗。') });
    }
  };

  const submitAvailability = async (retry = false, prepared = availabilityAction) => {
    if (selectedStaffId === null || prepared.payload === null) return;
    const currentStaffId = selectedStaffId;
    const actionGeneration = sliceGenerationRef.current;
    const payload = prepared.payload;
    const idempotencyKey = retry ? prepared.idempotencyKey : nextIntentKey('staff-availability');
    if (idempotencyKey === null) return;
    setAvailabilityAction((current) => ({ ...current, phase: 'apply_pending', idempotencyKey, message: null }));
    try {
      const receipt = await staffAvailabilityClient.applyChange(currentStaffId, payload, { idempotencyKey });
      if (!isCurrentSlice(actionGeneration)) return;
      setAvailabilityAction((current) => ({ ...current, phase: 'receipt_received', receipt }));
      const { generation, controller } = beginSliceRequest();
      setAvailabilityAction((current) => ({ ...current, phase: 'requery_loading' }));
      try {
        const updated = await requeryAvailability(currentStaffId, controller.signal, generation);
        if (updated === null || !isCurrentSlice(generation, controller.signal)) return;
        if (payload.action === 'end_pause') {
          const observedBlock = updated.find((block) => block.blockId === payload.block_id);
          const observedClosedPause = receipt.action === 'end_pause'
            && receipt.staff_id === currentStaffId
            && receipt.block.block_id === payload.block_id
            && receipt.block.end_date !== null
            && observedBlock?.staffId === currentStaffId
            && observedBlock.kind === 'paused_service'
            && observedBlock.status === 'effective'
            && observedBlock.endDate === receipt.block.end_date;
          setAvailabilityAction((current) => ({
            ...current,
            phase: observedClosedPause ? 'observed' : 'observation_failed',
            message: observedClosedPause
              ? null
              : '已受理恢復日期。最新紀錄尚未確認這筆變更，請點選「重新載入紀錄」。',
          }));
          return;
        }
        setAvailabilityAction((current) => ({ ...current, phase: 'observed', message: null }));
      } catch {
        if (!isCurrentSlice(generation, controller.signal)) return;
        setAvailabilityAction((current) => ({ ...current, phase: 'observation_failed', message: '變更已受理，無法查詢最新暫停紀錄。請點選「重新載入紀錄」。' }));
      }
    } catch (error) {
      if (!isCurrentSlice(actionGeneration)) return;
      if (error instanceof StaffAvailabilityConflictError) {
        setAvailabilityAction((current) => ({ ...current, phase: 'stale', message: error.message, idempotencyKey: null }));
      } else if (isAvailabilityOutcomeUnknown(error)) {
        setAvailabilityAction((current) => ({ ...current, phase: 'outcome_unknown', message: `結果未知：${errorMessage(error, '請以相同內容重試。')}` }));
      } else {
        setAvailabilityAction((current) => ({ ...current, phase: 'error', message: errorMessage(error, '不可服務期間套用失敗。'), idempotencyKey: null }));
      }
    }
  };

  const previewLifecycle = async (action: StaffLifecycleAction) => {
    if (
      selectedStaffId === null
      || lifecycle.status !== 'ready'
      || !lifecycleEffectiveAt
      || lifecycleAction.phase === 'preview_loading'
    ) return;
    const currentStaffId = selectedStaffId;
    const { generation, controller } = beginSliceRequest();
    setLifecycleAction((current) => ({ ...current, action, phase: 'preview_loading', payload: null, idempotencyKey: null, message: null }));
    try {
      const effectiveAt = `${lifecycleEffectiveAt}T00:00:00+08:00`;
      const preview = await staffLifecycleClient.preview(currentStaffId, action, {
        effective_at: effectiveAt,
        reason_code: lifecycleReasonCode.trim(),
      }, { signal: controller.signal });
      if (!isCurrentSlice(generation, controller.signal)) return;
      const payload: StaffLifecycleApplyPayload = {
        effective_at: effectiveAt,
        reason_code: lifecycleReasonCode.trim(),
        expected_version: lifecycle.data.version,
        preview_fingerprint: preview.preview_fingerprint,
      };
      const prepared = { action, phase: 'preview_ready' as const, preview, receipt: null, payload, idempotencyKey: null, message: null };
      setLifecycleAction(prepared);
      await submitLifecycle(false, prepared);
    } catch (error) {
      if (error instanceof StaffLifecycleAbortedError || !isCurrentSlice(generation, controller.signal)) return;
      setLifecycleAction({ ...initialActionState(), action, phase: error instanceof StaffLifecycleConflictError ? 'stale' : 'error', message: errorMessage(error, '任職異動預覽失敗。') });
    }
  };

  const requeryLifecycle = async (staffId: number, signal?: AbortSignal, generation?: number, preserveDraft = false): Promise<boolean> => {
    const view = await staffLifecycleClient.query(staffId, { signal });
    if (generation !== undefined && !isCurrentSlice(generation, signal)) return false;
    if (!mountedRef.current || signal?.aborted === true) return false;
    setLifecycle({ status: 'ready', data: adaptStaffLifecycleView(view) });
    if (view.state !== rosterLifecycle) {
      setDirectory((current) => ({ ...current, items: current.items.filter((staff) => staff.id !== staffId) }));
      views.invalidateStaff();
      notifyStaffDirectoryChanged(staffId);
      setDirectorySearch((current) => ({ ...current, items: current.items.filter((staff) => staff.id !== staffId) }));
    }
    if (!preserveDraft) setLifecycleReasonCode('');
    return true;
  };

  const refreshLifecycleAfterStale = async () => {
    if (selectedStaffId === null) return;
    const currentStaffId = selectedStaffId;
    const { generation, controller } = beginSliceRequest();
    setLifecycle({ status: 'loading' });
    try {
      const updated = await requeryLifecycle(currentStaffId, controller.signal, generation, lifecycleAction.phase === 'stale');
      if (!updated || !isCurrentSlice(generation, controller.signal)) return;
      setLifecycleAction({ ...initialActionState(), action: null });
    } catch (error) {
      if (!isCurrentSlice(generation, controller.signal)) return;
      setLifecycle({ status: 'error', message: errorMessage(error, '任職狀態重新查詢失敗。') });
    }
  };

  const submitLifecycle = async (retry = false, prepared = lifecycleAction) => {
    if (selectedStaffId === null || prepared.action === null || prepared.payload === null) return;
    const currentStaffId = selectedStaffId;
    const actionGeneration = sliceGenerationRef.current;
    const action = prepared.action;
    const payload = prepared.payload;
    const idempotencyKey = retry ? prepared.idempotencyKey : nextIntentKey('staff-lifecycle');
    if (idempotencyKey === null) return;
    setLifecycleAction((current) => ({ ...current, phase: 'apply_pending', idempotencyKey, message: null }));
    try {
      const receipt = await staffLifecycleClient.apply(currentStaffId, action, payload, { idempotencyKey });
      if (!isCurrentSlice(actionGeneration)) return;
      setLifecycleAction((current) => ({ ...current, phase: 'receipt_received', receipt }));
      const { generation, controller } = beginSliceRequest();
      setLifecycleAction((current) => ({ ...current, phase: 'requery_loading' }));
      try {
        const updated = await requeryLifecycle(currentStaffId, controller.signal, generation);
        if (!updated || !isCurrentSlice(generation, controller.signal)) return;
        setLifecycleAction((current) => ({ ...current, phase: 'observed', message: '已確認最新任職狀態' }));
      } catch {
        if (!isCurrentSlice(generation, controller.signal)) return;
        setLifecycleAction((current) => ({ ...current, phase: 'observation_failed', message: '變更已受理，無法查詢最新任職狀態。請點選「重新查詢任職狀態」。' }));
      }
    } catch (error) {
      if (!isCurrentSlice(actionGeneration)) return;
      if (error instanceof StaffLifecycleConflictError) {
        setLifecycleAction((current) => ({ ...current, phase: 'stale', message: error.message, idempotencyKey: null }));
      } else if (isLifecycleOutcomeUnknown(error)) {
        setLifecycleAction((current) => ({ ...current, phase: 'outcome_unknown', message: `結果未知：${errorMessage(error, '請以相同內容重試。')}` }));
      } else {
        setLifecycleAction((current) => ({ ...current, phase: 'error', message: errorMessage(error, '任職異動套用失敗。'), idempotencyKey: null }));
      }
    }
  };

  const loadNextPage = async () => {
    if (directory.status !== 'ready' && directory.status !== 'error') return;
    const nextCursor = directory.status === 'ready' ? directory.nextCursor : directory.retryCursor;
    if (nextCursor === null) return;
    const existingItems = directory.items;
    const cursor = nextCursor;
    const generation = requestGenerationRef.current + 1;
    requestGenerationRef.current = generation;
    activeControllerRef.current?.abort();
    const controller = new AbortController();
    activeControllerRef.current = controller;
    setDirectory({ status: 'loading-more', items: existingItems, nextCursor: cursor });
    try {
      const response = await staffDirectoryClient.queryPage(
        { pageSize: 200, afterId: cursor, includeProfile: true, lifecycleState: rosterLifecycle },
        { signal: controller.signal }
      );
      if (!mountedRef.current || generation !== requestGenerationRef.current) return;
      const page = adaptStaffDirectoryPage(response);
      setDirectory({
        status: 'ready',
        items: [...existingItems, ...page.items],
        nextCursor: page.nextCursor,
      });
    } catch (error) {
      if (
        error instanceof StaffDirectoryAbortedError ||
        !mountedRef.current ||
        generation !== requestGenerationRef.current
      ) return;
      setDirectory({
        status: 'error',
        items: existingItems,
        message: error instanceof Error ? error.message : '下一頁名冊載入失敗。',
        retryCursor: cursor,
      });
    }
  };

  const staffItems = useMemo(() => [...directory.items].sort(compareStaffUnionNumbers), [directory.items]);
  const eligibleEndPauseBlocks = availability.status === 'ready'
    ? availability.data.filter((block) => isEligibleEndPauseBlock(block, selectedStaffId))
    : [];
  const selectedEndPauseBlock = eligibleEndPauseBlocks.find((block) => block.blockId === endPauseBlockId) ?? null;
  const interactionLocked = actionLocksNavigation(availabilityAction.phase)
    || actionLocksNavigation(lifecycleAction.phase);
  const endPauseDisabledReason = availabilityAction.phase === 'stale'
    ? '資料已變更，請先重新查詢不可服務期間。'
    : eligibleEndPauseBlocks.length === 0
      ? (availability.status === 'ready'
          ? '沒有可恢復的無期限暫停接案紀錄。'
          : '正在載入暫停接案紀錄。')
      : selectedEndPauseBlock === null
        ? '請先選擇要結束的暫停接案紀錄。'
        : !endPauseResumeDate
          ? '請填寫恢復接案日期。'
          : interactionLocked
              ? '目前有其他操作進行中，請稍候。'
              : null;



  const { requestLeave } = useUnsavedNavigation();
  const rosterTabs: Array<{ id: StaffRosterTab; label: string }> = [
    { id: 'active', label: '現役月嫂' },
    { id: 'retired', label: '已退役月嫂' },
    { id: 'web', label: '履歷網頁' },
  ];
  if (canReviewStaff) rosterTabs.push({ id: 'applications', label: '新月嫂申請' });
  const selectedRosterTab: StaffRosterTab = showApplications ? 'applications' : showWebProfiles ? 'web' : rosterLifecycle;

  const latestRosterTab = useRef(selectedRosterTab);
  useLayoutEffect(() => { latestRosterTab.current = selectedRosterTab; }, [selectedRosterTab]);

  useEffect(() => {
    const openApplicationLink = () => {
      if (!canReviewStaff || window.location.hash.split('?')[0] !== '#staff') return;
      const query = staffHashQuery();
      if (query.get('tab') === 'applications') {
        requestLeave(() => { latestRosterTab.current = 'applications'; setApplicationId(query.get('id')); setSpecialTab('applications'); });
      }
    };
    window.addEventListener('hashchange', openApplicationLink);
    return () => window.removeEventListener('hashchange', openApplicationLink);
  }, [canReviewStaff, requestLeave]);

  function selectRosterTab(id: StaffRosterTab, focus?: () => void) {
    const priorTab = latestRosterTab.current;
    if (id === priorTab) return;
    const select = () => {
      latestRosterTab.current = id;
      if (id === 'applications' || id === 'web') {
        setApplicationId(null);
        setSpecialTab(id);
      } else {
        setSpecialTab(null);
        setRosterLifecycle(id);
      }
      // A previously opened notification can target the same exact hash again.
      if (staffHashQuery().get('tab') === 'applications' && window.location.hash.split('?')[0] === '#staff') {
        window.history.replaceState(window.history.state, '', '#staff');
      }
      focus?.();
    };
    if (id === 'web' || id === 'applications' || priorTab === 'web' || priorTab === 'applications') requestLeave(select);
    else select();
  }
  const openStaffDetail = (staff: StaffDirectoryCardViewModel) => {
    if (interactionLocked) return;
    if (selectedStaffId !== staff.id) invalidateSlice();
    setSelectedStaffId(staff.id);
    setSelectedStaff(staff);
    setOpenAtStatus(false);
  };

  useEffect(() => {
    if (drawerStaffId !== null && openAtStatus) statusSectionRef.current?.scrollIntoView({ block: 'start' });
  }, [drawerStaffId, openAtStatus]);

  const filteredStaffItems = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    const searchableItems = query && directorySearch.status === 'ready'
      ? directorySearch.items
      : staffItems;
    return searchableItems.filter((staff) => {
      if (query) {
        const matchId = (staff.unionNo ?? '').toLowerCase().includes(query);
        const matchName = staff.displayName.toLowerCase().includes(query);
        const matchPhone = staff.displayPhone.toLowerCase().includes(query);
        if (!matchId && !matchName && !matchPhone) return false;
      }
      return true;
    }).sort(compareStaffUnionNumbers);
  }, [directorySearch, staffItems, searchQuery]);

  const resetAvailabilityForm = () => {
    setShowAvailabilityForm(false);
    setAvailabilityKind('create_long_leave');
    setAvailabilityStart(todayIsoDate());
    setAvailabilityEnd(todayIsoDate());
    setAvailabilityReason('');
  };

  useEffect(() => {
    resetAvailabilityForm();
    setCancelReason('');
  }, [drawerStaffId]);

  useEffect(() => {
    if (availabilityAction.phase === 'observed') {
      resetAvailabilityForm();
      setCancelReason('');
      setEndPauseBlockId(null);
      setEndPauseReason('');
    }
  }, [availabilityAction.phase]);

  const availabilityToday = todayIsoDate();
  const availabilityState = (block: StaffAvailabilityBlockViewModel) => block.status === 'cancelled'
    ? 'cancelled' : block.startDate > availabilityToday ? 'upcoming'
      : block.endDate !== null && block.endDate < availabilityToday ? 'ended' : 'paused';
  const availabilityRecords = availability.status === 'ready' ? availability.data : [];
  const currentPauses = availabilityRecords.filter(block => availabilityState(block) === 'paused');
  const upcomingPauses = availabilityRecords.filter(block => availabilityState(block) === 'upcoming');
  const historicalPauses = availabilityRecords.filter(block => ['ended', 'cancelled'].includes(availabilityState(block)));
  const renderAvailabilityRecords = (blocks: StaffAvailabilityBlockViewModel[], label: string) => (
    <div className="staff-unavailability-table" role="table" aria-label={label}>
      <div className="staff-availability-row header" role="row"><span role="columnheader">類型</span><span role="columnheader">暫停期間</span><span role="columnheader">狀態／操作</span></div>
      {blocks.map(block => {
        const state = availabilityState(block);
        return <div className={`staff-availability-row is-${state}`} role="row" key={block.blockId}>
          <span role="cell">{block.kind === 'long_leave' ? '暫停接案' : '無期限暫停接案'}</span>
          <span role="cell">{block.startDate} ～ {block.endDate ?? '無期限'}</span>
          <span role="cell" className="staff-action-pair">
            <span className={`staff-availability-badge is-${state}`}>{({ cancelled: '已取消，不影響接案', upcoming: '尚未開始', ended: '已結束', paused: '暫停中' })[state]}</span>
            {(state === 'paused' || state === 'upcoming') && <button type="button" data-control-id="staff.availability.cancel.preview" className="staff-secondary-btn" disabled={interactionLocked || availabilityAction.phase === 'stale'} onClick={() => void previewAvailability({ action: 'cancel', block_id: block.blockId, reason: cancelReason.trim() })}>取消此期間</button>}
            {isEligibleEndPauseBlock(block, selectedStaffId) && <button type="button" className="staff-next-btn" aria-expanded={endPauseBlockId === block.blockId} disabled={interactionLocked || availabilityAction.phase === 'stale'} onClick={() => { setEndPauseBlockId(block.blockId); setEndPauseResumeDate(todayIsoDate()); setEndPauseReason(''); }}>{state === 'upcoming' ? '設定恢復日期' : '恢復接案'}</button>}
          </span>
        </div>;
      })}
    </div>
  );

  const renderAvailabilityWorkbench = () => (
    <section className="staff-workbench staff-availability-workbench" data-surface-id="staff.unavailability">
      <div className="staff-availability-header">
        <p className="staff-availability-person">{selectedStaff ? staffDisplayLabel(selectedStaff.unionNo, selectedStaff.displayName) : '請先選擇月嫂'}</p>
        {!showAvailabilityForm && <button type="button" className="staff-next-btn" aria-expanded={false} aria-controls="staff-availability-create-form" disabled={interactionLocked || availabilityAction.phase === 'stale'} onClick={() => { resetAvailabilityForm(); setShowAvailabilityForm(true); }}>新增</button>}
      </div>
      {availability.status === 'ready' && <div className={`staff-availability-summary ${currentPauses.length > 0 ? 'is-paused' : 'is-clear'}`} role="status" aria-label="目前暫停接案狀態">
        <strong>目前：{currentPauses.length > 0 ? '暫停接案中' : '未暫停接案'}</strong>
        <p>{currentPauses.length > 0 ? '目前位於暫停期間內，該期間不能安排新接案。' : '目前沒有生效中的暫停期間。'}{upcomingPauses.length > 0 ? ` 另有 ${upcomingPauses.length} 筆未來暫停。` : ''}</p>
        <small>實際可派工仍依案件日期、既有排班與資格判定。</small>
      </div>}
      {showAvailabilityForm && <section id="staff-availability-create-form" className="staff-holiday-op-card" aria-label="新增暫停接案">
        <h3 className="staff-op-title">新增暫停接案</h3>
        <div className="staff-op-grid staff-availability-form-grid">
          <label className="staff-op-field">類型<select aria-label="新增類型" value={availabilityKind} disabled={interactionLocked} onChange={event => { invalidateSlice(); setAvailabilityKind(event.target.value as typeof availabilityKind); setAvailabilityAction(initialActionState()); }}><option value="create_long_leave">暫停接案</option><option value="create_pause">無期限暫停接案</option></select></label>
          <label className="staff-op-field">開始日期<input type="date" data-control-id="staff.availability.range-start" value={availabilityStart} disabled={interactionLocked} onChange={event => { invalidateSlice(); setAvailabilityStart(event.target.value); setAvailabilityAction(initialActionState()); }} /></label>
          {availabilityKind === 'create_long_leave' && <label className="staff-op-field">結束日期<input type="date" data-control-id="staff.availability.range-end" value={availabilityEnd} disabled={interactionLocked} onChange={event => { invalidateSlice(); setAvailabilityEnd(event.target.value); setAvailabilityAction(initialActionState()); }} /></label>}
        </div>
        {availabilityKind === 'create_pause' && <p className="staff-op-hint">從開始日期起暫停接案，直到另行設定恢復接案日期。</p>}
        <label className="staff-op-field">備註（選填）<input aria-label="新增暫停備註（選填）" value={availabilityReason} maxLength={500} disabled={interactionLocked} onChange={event => { invalidateSlice(); setAvailabilityReason(event.target.value); setAvailabilityAction(initialActionState()); }} /></label>
        <div className="staff-op-actions">
          <button type="button" className="staff-secondary-btn" disabled={interactionLocked} onClick={resetAvailabilityForm}>取消新增</button>
          <button type="button" data-control-id="staff.availability.create.preview" className="staff-primary-btn" disabled={selectedStaffId === null || !availabilityStart || (availabilityKind === 'create_long_leave' && !availabilityEnd) || interactionLocked || availabilityAction.phase === 'preview_loading' || availabilityAction.phase === 'stale'} onClick={() => void previewAvailability({ action: availabilityKind, reason: availabilityReason.trim(), start_date: availabilityStart, ...(availabilityKind === 'create_long_leave' ? { end_date: availabilityEnd } : {}) })}>儲存新增</button>
        </div>
      </section>}
      {(availability.status === 'idle' || availability.status === 'loading') && <p role="status">正在載入暫停接案紀錄…</p>}
      {availability.status === 'error' && <div className="staff-directory-message error" role="alert">{availability.message}<button type="button" className="staff-next-btn" onClick={() => void queryAvailability()}>重試不可服務期間</button></div>}
      {availability.status === 'ready' && <>
        {availabilityRecords.length === 0 && <p className="staff-availability-empty">無</p>}
        {currentPauses.length > 0 && renderAvailabilityRecords(currentPauses, '目前暫停紀錄')}
        {upcomingPauses.length > 0 && <section className="staff-availability-record-group" aria-label="未來暫停"><h3>未來暫停</h3>{renderAvailabilityRecords(upcomingPauses, '未來暫停紀錄')}</section>}
        {historicalPauses.length > 0 && <details key={selectedStaffId} className="staff-availability-history"><summary>歷史與已取消紀錄（{historicalPauses.length}）</summary>{renderAvailabilityRecords(historicalPauses, '歷史與已取消紀錄')}</details>}
        {(currentPauses.length > 0 || upcomingPauses.length > 0) && <details className="staff-availability-cancel-note"><summary>取消紀錄備註（選填）</summary><label className="staff-op-field">備註（選填）<input aria-label="取消暫停備註（選填）" value={cancelReason} maxLength={500} disabled={interactionLocked} onChange={event => { invalidateSlice(); setCancelReason(event.target.value); setAvailabilityAction(initialActionState()); }} /></label></details>}
      </>}
      {availabilityAction.preview && ['preview_ready', 'apply_pending', 'receipt_received', 'requery_loading'].includes(availabilityAction.phase) && <div className="staff-action-status">正在儲存並更新暫停紀錄…</div>}
      {availabilityAction.phase === 'observed' && availabilityAction.receipt && <div className="staff-action-status" role="status" aria-label="不可服務期間變更結果">{availabilityAction.receipt.action === 'cancel' ? '這筆暫停紀錄已取消，不再影響接案。' : availabilityAction.receipt.action === 'end_pause' ? `已設定 ${availabilityAction.payload?.resume_date} 起恢復接案。` : '暫停紀錄已儲存。'}</div>}
      {availabilityAction.phase === 'stale' ? <div className="staff-action-status error inline-alert-row" role="alert">
        <span>{availabilityAction.message || '資料已更新'}</span><span>請重新載入（已輸入內容將保留）。</span>
        <button type="button" className="staff-next-btn" disabled={availability.status === 'loading'} onClick={() => void queryAvailability()}>重新載入紀錄</button>
      </div> : availabilityAction.message && availabilityAction.phase !== 'observed' && <div className={`staff-action-status ${availabilityAction.phase === 'error' ? 'error' : ''}`} role="status">{availabilityAction.message}</div>}
      {availabilityAction.phase === 'observation_failed' && <button type="button" className="staff-next-btn" onClick={() => void queryAvailability()}>重新載入紀錄</button>}
      {availabilityAction.phase === 'outcome_unknown' && <button type="button" className="staff-next-btn" onClick={() => void submitAvailability(true)}>以相同內容重試</button>}
      {selectedEndPauseBlock && <section className="staff-holiday-op-card" data-surface-id="staff.availability.end-pause" aria-label="恢復接案設定">
        <h3 className="staff-op-title">恢復接案</h3>
        <p>{selectedEndPauseBlock.startDate} 起的無期限暫停接案</p>
        <label className="staff-op-field">恢復接案日期<input type="date" value={endPauseResumeDate} disabled={interactionLocked || availabilityAction.phase === 'stale'} onChange={event => { invalidateSlice(); setEndPauseResumeDate(event.target.value); setAvailabilityAction(initialActionState()); }} /></label>
        <label className="staff-op-field">備註（選填）<input aria-label="恢復接案備註（選填）" value={endPauseReason} maxLength={500} disabled={interactionLocked} onChange={event => { invalidateSlice(); setEndPauseReason(event.target.value); setAvailabilityAction(initialActionState()); }} /></label>
        {endPauseDisabledReason && <p role="status">{endPauseDisabledReason}</p>}
        <div className="staff-op-actions"><button type="button" className="staff-secondary-btn" disabled={interactionLocked} onClick={() => { setEndPauseBlockId(null); setEndPauseReason(''); }}>取消設定</button><button type="button" data-control-id="staff.availability.end-pause" className="staff-primary-btn" disabled={!endPauseResumeDate || interactionLocked || availabilityAction.phase === 'stale' || availabilityAction.phase === 'preview_loading'} onClick={() => void previewAvailability({ action: 'end_pause', block_id: selectedEndPauseBlock.blockId, resume_date: endPauseResumeDate, reason: endPauseReason.trim() })}>儲存恢復接案</button></div>
      </section>}
    </section>
  );
  useUnsavedDraft('月嫂請假與暫停', { '開始日期': showAvailabilityForm ? availabilityStart : undefined, '結束日期': showAvailabilityForm && availabilityKind === 'create_long_leave' ? availabilityEnd : undefined, '類型': showAvailabilityForm ? availabilityKind : undefined, '新增備註': availabilityReason, '取消備註': cancelReason, '恢復日期': selectedEndPauseBlock ? endPauseResumeDate : undefined, '恢復備註': endPauseReason }, { enabled: selectedStaff !== null, busy: interactionLocked, baseline: { '開始日期': showAvailabilityForm ? todayIsoDate() : undefined, '結束日期': showAvailabilityForm && availabilityKind === 'create_long_leave' ? todayIsoDate() : undefined, '類型': showAvailabilityForm ? 'create_long_leave' : undefined, '新增備註': '', '取消備註': '', '恢復日期': selectedEndPauseBlock ? todayIsoDate() : undefined, '恢復備註': '' }, discard: () => { resetAvailabilityForm(); setCancelReason(''); setEndPauseBlockId(null); setEndPauseReason(''); } });
  useUnsavedDraft('月嫂任職狀態', { '狀態生效日': lifecycleEffectiveAt, '狀態原因': lifecycleReasonCode }, { enabled: selectedStaff !== null, busy: interactionLocked, resetKey: lifecycleAction.phase === 'observed' ? lifecycleAction.receipt : null, discard: () => { setLifecycleEffectiveAt(''); setLifecycleReasonCode(''); } });


  const exportStaffRoster = async () => {
    if (exportingRoster) return;
    setExportingRoster(true);
    setRosterExportMessage(null);
    setRosterExportError(null);
    try {
      const artifact = await staffDirectoryClient.downloadStaffRoster();
      const objectUrl = URL.createObjectURL(artifact.blob);
      const anchor = document.createElement('a');
      anchor.href = objectUrl;
      anchor.download = artifact.filename;
      anchor.click();
      URL.revokeObjectURL(objectUrl);
      setRosterExportMessage('月嫂名冊 Excel 已下載。');
    } catch (caught) {
      setRosterExportError(caught instanceof Error ? caught.message : '月嫂名冊匯出失敗。');
    } finally {
      setExportingRoster(false);
    }
  };

  return (
    <div data-surface-id="staff.page">
      <ManagementPageHeader title="👥 服務人員與工會成員名冊" description="即時搜尋月嫂、檢視資格主檔、設定接案偏好、維護長假留停與辦理人事異動。" />


      <div className="staff-toolbar-card" data-surface-id="staff.toolbar">
        <div className="staff-filter-pills staff-roster-tabs" role="tablist" aria-label="月嫂名冊與履歷">
          {rosterTabs.map(({ id, label }, index) => (
            <button
              key={id}
              id={`${rosterTabsId}-${id}`}
              type="button"
              role="tab"
              aria-selected={selectedRosterTab === id}
              aria-controls={`${rosterTabsId}-${id === 'web' || id === 'applications' ? `${id}-panel` : 'panel'}`}
              tabIndex={selectedRosterTab === id ? 0 : -1}
              className={`staff-filter-pill ${selectedRosterTab === id ? 'active' : ''}`}
              disabled={interactionLocked}
              onClick={() => selectRosterTab(id)}
              onKeyDown={(event) => {
                if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
                event.preventDefault();
                const next = event.key === 'Home' ? 0 : event.key === 'End' ? rosterTabs.length - 1
                  : (index + (event.key === 'ArrowLeft' ? rosterTabs.length - 1 : 1)) % rosterTabs.length;
                const target = rosterTabs[next];
                if (!target) return;
                const tab = event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>('[role="tab"]')[next];
                selectRosterTab(target.id, () => tab?.focus());
              }}
            >{label}{id === 'applications' && pendingApplicationCount !== null && <span className="staff-application-count" aria-label={`${pendingApplicationCount} 件待審核`}> {pendingApplicationCount}</span>}</button>
          ))}
        </div>
        {!showWebProfiles && !showApplications && <>
        <div className="staff-search-input-row">
          <div className="staff-search-input-box">
            <span className="search-icon" aria-hidden="true">🔍</span>
            <input
              type="text"
              aria-label="即時搜尋月嫂"
              placeholder="搜尋工會編號、月嫂姓名或電話…"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>
          {searchQuery && (
            <button
              type="button"
              className="staff-clear-btn"
              onClick={() => setSearchQuery('')}
            >
              ✕ 清除搜尋
            </button>
          )}
          <button
            type="button"
            className="staff-clear-btn"
            disabled={exportingRoster}
            onClick={() => void exportStaffRoster()}
          >
            {exportingRoster ? '匯出中…' : '匯出月嫂名冊'}
          </button>
        </div>
        {rosterExportMessage && <div className="staff-directory-message" role="status">{rosterExportMessage}</div>}
        {rosterExportError && <div className="staff-directory-message error" role="alert">{rosterExportError}</div>}
        <span className="staff-directory-count" role="status">
          {searchQuery.trim()
            ? directorySearch.status === 'loading' || directorySearch.status === 'idle'
              ? '搜尋中…'
              : directorySearch.status === 'error'
                ? '搜尋未完成'
                : `搜尋結果 ${filteredStaffItems.length} 位服務人員`
            : directory.status === 'error' && directory.items.length === 0
              ? '名冊未載入完成'
              : directory.status === 'loading'
                ? directory.items.length > 0 ? `目前已載入 ${directory.items.length} 位，名冊仍在載入` : '名冊載入中…'
                : `目前已載入 ${directory.items.length} 位服務人員`}
        </span>
        </>}
      </div>

      {showApplications ? <section id={`${rosterTabsId}-applications-panel`} role="tabpanel" aria-labelledby={`${rosterTabsId}-applications`}>
        <StaffApplicationsReview key={applicationId ?? ''} initialId={applicationId} onPendingCount={setPendingApplicationCount}
          onApproved={refreshApprovedStaff} />
      </section> : showWebProfiles ? <section id={`${rosterTabsId}-web-panel`} role="tabpanel" aria-labelledby={`${rosterTabsId}-web`}>
        <StaffWebProfileManagement initialTab={staffHashQuery().get('view') === 'review' ? 'review' : 'templates'} />
      </section> : <>
        <section data-surface-id="staff.directory" role="tabpanel" id={`${rosterTabsId}-panel`} aria-labelledby={`${rosterTabsId}-${rosterLifecycle}`}>
          {directory.status === 'loading' && (
            <div className="staff-directory-message" data-control-id="staff.directory.query" role="status">
              {directory.items.length > 0
                ? '名冊尚未完整載入，工會編號排序與人數會在載入完成後更新。'
                : '正在載入服務人員摘要名冊…'}
            </div>
          )}
          {directory.status === 'error' && (
            <div className="staff-directory-message error" role="alert">
              載入服務人員名冊失敗：{directory.message}
              <button type="button" className="staff-next-btn" onClick={() => directory.retryCursor === null ? void loadInitialDirectory() : void loadNextPage()}>
                {directory.retryCursor === null ? '重試名冊查詢' : '重試載入下一頁'}
              </button>
            </div>
          )}
          {directory.status === 'ready' && staffItems.length === 0 && (
            <div className="staff-directory-message" role="status">{rosterLifecycle === 'active' ? '目前沒有現役月嫂。' : '目前沒有已退役月嫂。'}</div>
          )}

          {searchQuery.trim() && directorySearch.status === 'loading' && (
            <div className="staff-directory-message" role="status">正在搜尋完整服務人員名冊，目前只比對已載入的人員。</div>
          )}
          {searchQuery.trim() && directorySearch.status === 'error' && (
            <div className="staff-directory-message error" role="alert">搜尋服務人員失敗：{directorySearch.message}</div>
          )}

          {directory.status === 'ready' && staffItems.length > 0 && directorySearch.status === 'ready' && filteredStaffItems.length === 0 && (
            <div className="staff-directory-message" role="status">
              找不到符合「{searchQuery.trim()}」的服務人員。
              <button type="button" className="staff-next-btn" onClick={() => setSearchQuery('')}>
                清除搜尋
              </button>
            </div>
          )}

          {filteredStaffItems.length > 0 && (
            <div className="staff-directory-frame">
              <div className="staff-directory-toolbar">
                <span><span id={`${rosterTabsId}-directory-title`}>月嫂名冊清單</span>（顯示 {filteredStaffItems.length} 位）</span>
                <RosterColumnPicker layout={staffTableLayout} disabled={interactionLocked} />
              </div>
              <div className="staff-directory-table-wrap" role="region" aria-label="月嫂完整主檔清單，可橫向捲動" tabIndex={0} aria-busy={directory.status === 'loading-more'}>
                <table
                  ref={staffTableRef}
                  aria-labelledby={`${rosterTabsId}-directory-title`}
                  className="staff-directory-table roster-table-adjustable"
                  style={{ width: `${staffTableLayout.totalWidth}px` }}
                >
                  <RosterColGroup layout={staffTableLayout} />
                  <thead>
                    <tr>
                      {staffTableLayout.orderedVisibleColumns.map((col) => {
                        const thProps = staffTableLayout.getThProps(col.id);
                        return (
                          <th key={col.id} scope="col" {...thProps}>
                            <span>{col.label}</span>
                            <RosterColumnResizer
                              columnId={col.id}
                              label={col.label}
                              layout={staffTableLayout}
                              tableRef={staffTableRef}
                            />
                          </th>
                        );
                      })}
                    </tr>
                  </thead>
                  <tbody>
                    {filteredStaffItems.map((staff) => (
                      <tr key={staff.id} data-control-id={`staff.row.${staff.id}`} tabIndex={interactionLocked ? -1 : 0}
                        aria-label={`開啟 ${staff.displayName} 的詳情`} aria-haspopup="dialog"
                        aria-expanded={selectedStaff?.id === staff.id} aria-disabled={interactionLocked}
                        className={selectedStaff?.id === staff.id ? 'is-selected' : undefined}
                        onClick={(event) => { if (!interactionLocked) { event.currentTarget.focus(); openStaffDetail(staff); } }}
                        onKeyDown={(event) => {
                          if (event.target !== event.currentTarget) return;
                          if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openStaffDetail(staff); }
                        }}>
                        {staffTableLayout.orderedVisibleColumns.map((col) => {
                          const tdProps = staffTableLayout.getTdProps(col.id);
                          if (col.id === 'actions') {
                            return (
                              <td key={col.id} {...tdProps}>
                                <button
                                  type="button"
                                  data-control-id={`staff.drawer.open.${staff.id}`}
                                  className="staff-view-btn"
                                  aria-label={`查看 ${staff.displayName} 的詳情`}
                                  aria-haspopup="dialog"
                                  disabled={interactionLocked}
                                  onClick={(event) => { event.stopPropagation(); openStaffDetail(staff); }}
                                >
                                  查看詳情 →
                                </button>
                                <button
                                  type="button"
                                  data-control-id={`staff.lifecycle.open.${staff.id}`}
                                  className="sr-only"
                                  disabled={interactionLocked}
                                  onClick={(event) => {
                                    event.stopPropagation();
                                    invalidateSlice();
                                    setSelectedStaffId(staff.id);
                                    setSelectedStaff(staff);
                                    setOpenAtStatus(true);
                                  }}
                                >
                                  辦理退役／復職
                                </button>
                              </td>
                            );
                          }
                          const cell = renderStaffDataCell(staff, col.id);
                          return (
                            <td key={col.id} {...tdProps} title={cell.title}>
                              {cell.content}
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {!searchQuery.trim() && directory.status === 'ready' && directory.nextCursor !== null && (
            <div className="staff-pagination">
              <button type="button" data-control-id="staff.directory.next-page" className="staff-next-btn" disabled={interactionLocked} onClick={() => void loadNextPage()}>
                載入下一頁
              </button>
            </div>
          )}
          {directory.status === 'loading-more' && <div className="staff-directory-message" role="status">正在載入下一頁摘要…</div>}
        </section>

      <Drawer
        isOpen={selectedStaff !== null}
        closeDisabled={interactionLocked}
        onClose={() => { if (!interactionLocked) setSelectedStaff(null); }}
        title={`月嫂詳情 — ${selectedStaff ? staffDisplayLabel(selectedStaff.unionNo, selectedStaff.displayName) : ''}`}
        size="wide"
        footer={
          <div className="staff-drawer-footer">
            <button type="button" data-control-id="staff.drawer.close" className="staff-close-btn" disabled={interactionLocked} onClick={() => requestLeave(() => setSelectedStaff(null))}>關閉</button>
          </div>
        }
      >
        {selectedStaff && (
          <div className="staff-drawer-content">
            <div style={{ display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
              <button type="button" className="staff-next-btn" disabled={interactionLocked} onClick={() => requestLeave(() => { window.location.hash = `reports?staff_id=${selectedStaff.id}`; })}>查看表現分析</button>
              <button type="button" className="staff-next-btn" disabled={interactionLocked} onClick={() => requestLeave(() => { window.location.hash = `line-management?tab=staff_liff_preview&staff_id=${selectedStaff.id}`; })}>月嫂 LIFF 預覽</button>
            </div>
            {/* 完整資格主檔：個資、履歷、銀行與接案條件 */}
              <section className="staff-drawer-section" data-surface-id="staff.qualification-master" aria-label="完整資格主檔">
                <h2 className="staff-management-title">📋 完整資格主檔</h2>
                <p>每區須單獨儲存。存好本區再修改下一區。</p>
                {/* 基本資料摘要卡片 */}
                <div style={{ background: '#fffdfc', border: '1px solid #dec0b6', borderRadius: '12px', padding: '16px', marginBottom: '18px' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
                      <div className="staff-avatar" style={{ width: '44px', height: '44px', fontSize: '1.3rem', display: 'flex', alignItems: 'center', justifyContent: 'center', background: '#ffe4d6', borderRadius: '50%' }}>👩‍🍼</div>
                      <div>
                        <div style={{ fontSize: '1.15rem', fontWeight: 700, color: '#4a2818' }}>
                          <span className="staff-id-badge">工會編號：{selectedStaff.unionNo ?? '未設定'}</span> {selectedStaff.displayName}
                        </div>
                        <div style={{ fontSize: '0.85rem', color: '#74593f', marginTop: '2px' }}>聯絡電話：{selectedStaff.displayPhone}</div>
                      </div>
                    </div>
                    {lifecycle.status === 'ready' && (
                      <span className={`staff-unavailable-pill ${lifecycle.data.state === 'retired' ? 'retired' : 'active'}`}>
                        {lifecycle.data.stateLabel}
                      </span>
                    )}
                  </div>
                </div>

                <h3 style={{ margin: '0 0 10px', fontSize: '1.05rem', color: '#7c2d12', fontWeight: 700 }}>
                  👤 個人與聯絡資料
                </h3>
                {profile.status === 'loading' && <p role="status">正在載入個人與聯絡資料…</p>}
                {profile.status === 'error' && (
                  <div role="alert">
                    <p>{profile.message}</p>
                    <button type="button" className="staff-next-btn" onClick={() => setSliceRetryGeneration((value) => value + 1)}>重試個人資料</button>
                  </div>
                )}
                {profile.status === 'ready' && (
                  <div data-surface-id="staff.profile-detail" data-testid="staff-profile-detail">
                    <StaffRegistryEditor key={profile.data.staff_id} profile={profile.data} onUpdated={() => refreshProfile(profile.data.staff_id, sliceGenerationRef.current, sliceControllerRef.current?.signal)} />
                  </div>
                )}

                <section data-surface-id="staff.qualification.preferences">
                  {selectedStaffId !== null && <>
                    <StaffCasePreferenceManualEditor
                      key={selectedStaffId}
                      staffId={selectedStaffId}
                      directEditing
                      surfaceId="staff.qualification.case-preference-manual"
                      onUpdated={() => setSliceRetryGeneration(value => value + 1)}
                      qualificationEditor={<StaffQualificationEditor key={selectedStaffId} staffId={selectedStaffId} onUpdated={() => setSliceRetryGeneration(value => value + 1)} />}
                    />
                    <StaffWebFileManagement key={selectedStaffId} staffId={selectedStaffId} staffName={selectedStaff.displayName} canWrite={sessionClient.getUser()?.capabilities.includes('data_browser.write') === true} />
                  </>}
                </section>
              </section>
            {/* 接案狀態管理 (採用國定假日 QUERY → PREVIEW → APPLY → RECEIPT 工作台模式) */}
              <section className="staff-drawer-section" data-surface-id="staff.availability-management" aria-label="接案狀態管理" ref={statusSectionRef}>
                <h2 className="staff-management-title">🏖️ 接案狀態管理</h2>
                {renderAvailabilityWorkbench()}
                {/* 區塊 1: 📇 人事任職狀態與異動辦理 */}
                <div className="staff-holiday-workbench" data-surface-id="staff.lifecycle">
                  <header className="staff-workbench-header">
                    <div>
                      <p className="staff-workbench-kicker">查詢 → 儲存</p>
                      <h2 className="staff-workbench-title">📇 人事任職狀態與異動辦理</h2>
                      <p className="staff-workbench-desc">選擇退役或復職，再填生效日。</p>
                    </div>
                    <div style={{ display: 'flex', gap: '10px', alignItems: 'center' }}>
                      <span className={`staff-unavailable-pill ${lifecycle.status === 'ready' && lifecycle.data.state === 'retired' ? 'retired' : 'active'}`}>
                        {lifecycle.status === 'ready'
                          ? lifecycle.data.stateLabel
                          : lifecycle.status === 'loading'
                            ? '正在查詢任職狀態'
                            : lifecycle.status === 'error'
                              ? '任職狀態載入失敗'
                              : '尚未查詢任職狀態'}
                      </span>
                    </div>
                  </header>

                  {lifecycle.status === 'loading' && <p role="status">正在載入人事異動主檔…</p>}
                  {lifecycle.status === 'error' && (
                    <div role="alert" className="staff-directory-message error">
                      <p>{lifecycle.message}</p>
                      <button type="button" className="staff-next-btn" onClick={() => setSliceRetryGeneration((value) => value + 1)}>重試任職狀態</button>
                    </div>
                  )}
                  {lifecycle.status === 'ready' && (
                    <div className="staff-holiday-meta-bar">
                      <span>最近生效時間：{lifecycle.data.displayEffectiveAt}</span>
                      <span>最近異動原因：{lifecycle.data.reasonCode ?? '—'}</span>
                    </div>
                  )}
                  {lifecycle.status === 'idle' && <p>請先選擇服務人員。</p>}

                  {lifecycle.status === 'ready' && (
                    <ul className="staff-holiday-list">
                      <li className="staff-holiday-item">
                        <div className="staff-item-left">
                          <span className="staff-item-date-badge">📅 {lifecycle.data.displayEffectiveAt} 起生效</span>
                          <span className="staff-item-title">{staffDisplayLabel(selectedStaff.unionNo, selectedStaff.displayName)}任職狀態</span>
                          <span className={`staff-item-tag ${lifecycle.data.state === 'retired' ? 'retired' : ''}`}>
                            {lifecycle.data.state === 'retired' ? '⚪ 已退役' : '🟢 正常在職中'}
                          </span>
                        </div>
                        <div>
                          {lifecycle.data.canRetire && (
                            <button
                              type="button"
                              className="staff-btn-item-edit"
                              onClick={() => {
                                invalidateSlice();
                                setLifecycleAction({ ...initialActionState(), action: 'retirement' });
                                setShowLifecycleForm(!showLifecycleForm || lifecycleAction.action !== 'retirement');
                              }}
                            >
                              {showLifecycleForm && lifecycleAction.action === 'retirement' ? '✕ 收合設定' : '✏️ 辦理退役登記'}
                            </button>
                          )}
                          {lifecycle.data.canReactivate && (
                            <button
                              type="button"
                              className="staff-btn-item-edit"
                              onClick={() => {
                                invalidateSlice();
                                setLifecycleAction({ ...initialActionState(), action: 'reactivation' });
                                setShowLifecycleForm(!showLifecycleForm || lifecycleAction.action !== 'reactivation');
                              }}
                            >
                              {showLifecycleForm && lifecycleAction.action === 'reactivation' ? '✕ 收合設定' : '✏️ 辦理復職登記'}
                            </button>
                          )}
                        </div>
                      </li>
                    </ul>
                  )}

                  {/* 內嵌操作設定面板 (點擊辦理登記按鈕後展開，未展開時以 sr-only 維護測試相容) */}
                  <div className={showLifecycleForm ? 'staff-holiday-op-card' : 'sr-only'}>
                    <h3 className="staff-op-title">
                      ⚙️ 人事任職狀態變更設定
                    </h3>

                    <div className="staff-op-grid">
                      <label className="staff-op-field">
                        異動動作
                        <select disabled value={lifecycleAction.action ?? (lifecycle.status === 'ready' && lifecycle.data.state === 'retired' ? 'reactivation' : 'retirement')}>
                          <option value="retirement">辦理退役</option>
                          <option value="reactivation">辦理復職</option>
                        </select>
                      </label>
                      <label className="staff-op-field">
                        生效日期
                        <input
                          type="date"
                          disabled={interactionLocked || lifecycleAction.phase === 'stale'}
                          value={lifecycleEffectiveAt}
                          onChange={(event) => {
                            invalidateSlice();
                            setLifecycleEffectiveAt(event.target.value);
                            setLifecycleAction((prev) => ({ ...prev, phase: 'idle', preview: null, message: null }));
                          }}
                        />
                      </label>
                      <label className="staff-op-field">
                        異動原因（選填）
                        <select
                          disabled={interactionLocked || lifecycleAction.phase === 'stale'}
                          value={lifecycleReasonCode}
                          onChange={(event) => {
                            invalidateSlice();
                            setLifecycleReasonCode(event.target.value);
                            setLifecycleAction((prev) => ({ ...prev, phase: 'idle', preview: null, message: null }));
                          }}
                        >
                          <option value="">不填寫</option>
                          {lifecycle.status === 'ready' && lifecycle.data.state === 'retired' ? (
                            <option value="returned_to_service">恢復服務</option>
                          ) : <>
                            <option value="left_union">離會</option>
                            <option value="no_longer_available">不再接案</option>
                            <option value="qualification_changed">資格異動</option>
                          </>}
                        </select>
                      </label>
                    </div>

                    <p id="staff-lifecycle-guidance" style={{ fontSize: '0.8rem', color: 'var(--md-sys-color-error)', margin: '2px 0 6px' }}>
                      退役生效日期是停止接案的日期；仍有未結束案件時，須先完成案件或辦理改派。已退役者可辦理復職；原因可選填。
                    </p>

                    <div className="staff-op-actions">
                      {(lifecycleAction.action === 'retirement' || (!lifecycleAction.action && lifecycle.status === 'ready' && lifecycle.data.canRetire)) && (
                        <>
                          <button
                            type="button"
                            aria-describedby="staff-lifecycle-guidance"
                            data-control-id="staff.lifecycle.retirement.preview"
                            className="staff-secondary-btn"
                            style={{ flex: 1 }}
                            disabled={lifecycle.status !== 'ready' || !lifecycle.data.canRetire || !lifecycleEffectiveAt || interactionLocked || lifecycleAction.phase === 'stale' || lifecycleAction.phase === 'preview_loading'}
                            onClick={() => void previewLifecycle('retirement')}
                          >
                            {lifecycleAction.phase === 'preview_loading' && lifecycleAction.action === 'retirement' ? '⏳ 處理中…' : '辦理退役'}
                          </button>
                        </>
                      )}

                      {(lifecycleAction.action === 'reactivation' || (!lifecycleAction.action && lifecycle.status === 'ready' && lifecycle.data.canReactivate)) && (
                        <>
                          <button
                            type="button"
                            aria-describedby="staff-lifecycle-guidance"
                            data-control-id="staff.lifecycle.reactivation.preview"
                            className="staff-secondary-btn"
                            style={{ flex: 1 }}
                            disabled={lifecycle.status !== 'ready' || !lifecycle.data.canReactivate || !lifecycleEffectiveAt || interactionLocked || lifecycleAction.phase === 'stale' || lifecycleAction.phase === 'preview_loading'}
                            onClick={() => void previewLifecycle('reactivation')}
                          >
                            {lifecycleAction.phase === 'preview_loading' && lifecycleAction.action === 'reactivation' ? '⏳ 處理中…' : '辦理復職'}
                          </button>
                        </>
                      )}

                      {lifecycleAction.phase === 'observation_failed' && (
                        <button type="button" className="staff-secondary-btn" onClick={() => void refreshLifecycleAfterStale()}>
                          重新查詢任職狀態
                        </button>
                      )}
                      {lifecycleAction.phase === 'outcome_unknown' && (
                        <button type="button" className="staff-primary-btn" onClick={() => void submitLifecycle(true)}>
                          以相同內容重試
                        </button>
                      )}
                    </div>

                    {lifecycleAction.preview && (
                      <div className="staff-action-status" style={{ marginTop: '6px' }}>
                        ✅ <strong>變更檢查結果：</strong>{lifecycleAction.action === 'retirement' ? '辦理退役' : '辦理復職'} ｜ 生效時間：{lifecycleEffectiveAt} ｜ 變更後狀態：<strong>{lifecycleAction.preview.after_state === 'retired' ? '已退役' : '在職'}</strong>
                      </div>
                    )}
                    {lifecycleAction.phase === 'stale' ? (
                      <div role="alert" className="staff-action-status error inline-alert-row">
                        <span>{lifecycleAction.message || '資料已更新'}</span><span>請重新載入（已輸入內容將保留）。</span>
                        <button type="button" className="staff-secondary-btn" disabled={lifecycle.status === 'loading'} onClick={() => void refreshLifecycleAfterStale()}>重新查詢任職狀態</button>
                      </div>
                    ) : lifecycleAction.message && (
                      <div className={`staff-action-status ${lifecycleAction.phase === 'error' ? 'error' : ''}`} role="status" style={{ marginTop: '6px' }}>
                        {lifecycleAction.message}
                      </div>
                    )}
                  </div>
                </div>


              </section>
          </div>
        )}
      </Drawer>
      </>}
    </div>
  );
};

function staffHashQuery() {
  const query = window.location.hash.split('?')[1] ?? '';
  return new URLSearchParams(query);
}

function requestedProfileChange(): number | null {
  const value = staffHashQuery().get('profile_request');
  const id = Number(value);
  return Number.isSafeInteger(id) && id > 0 ? id : null;
}

export const StaffPage: React.FC = () => {
  const [requestId, setRequestId] = useState(requestedProfileChange);
  useEffect(() => {
    const update = () => setRequestId(requestedProfileChange());
    window.addEventListener('hashchange', update);
    return () => window.removeEventListener('hashchange', update);
  }, []);
  return requestId === null ? <StaffRosterPage /> : <StaffProfileChangeReview
    key={requestId} requestId={requestId} returnToWeb={staffHashQuery().get('return') === 'web'} />;
};

export default StaffPage;
