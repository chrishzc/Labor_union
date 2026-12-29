import { FullSubsidyCashSettlementPreview } from './FullSubsidyCashSettlementPreview';
import { useUnsavedDraft, useUnsavedNavigation } from './UnsavedChanges';
import { MatchingPlanSyncNotice } from './MatchingPlanSyncNotice';
import { matchingPlanSyncRevision, type MatchingPlanSync } from '../api/orders/matching_plan_sync_schemas';
import { useStaffIdentityLabels } from './StaffIdentityProvider';
import { OrderCaregiverScheduleCalendars } from './OrderCaregiverScheduleCalendars';
import { OrderServiceDateCalendar } from './OrderServiceDateCalendar';
import SharedShiftTemplatesDialog from './SharedShiftTemplatesDialog';
import { HistoricalAccountingPending } from './HistoricalCorrectionAccounting';
import './OrderWorkbenchV2Drawer.css';
/**
 * File: OrderTermsMutationPanel.tsx
 * Description: 訂單條款編輯、排班試算、預覽與套用。
 */

import { useEffect, useRef, useState, type FC } from 'react';
import {
  orderTermsMutationClient,
  type OrderTermsPreview,
  type OrderTermsReceipt,
  type OrderTermsApplyPayload,
} from '../api/orders/order_terms_mutation_client';
import { schedulePrecisionClient, type SchedulePrecisionRequest } from '../api/scheduling/schedule_precision_client';
import { formatOrderMutationError, isDefinitiveOrderMutationRejection } from '../api/orders/order_mutation_errors';
import type { OrderTerms } from '../api/orders/order_query_schemas';
import type { OrderedPricingChoice } from '../api/orders/ordered_pricing_schemas';
import { OrderedServicePlanFields, choiceForOption, orderedPlanError, orderedPlanSignature, orderedPlanSummary } from './OrderedServicePlanFields';

interface OrderTermsMutationPanelProps {
  caseNo: string;
  query: OrderTerms;
  fromRegistry?: boolean;
  onObserved?: () => void | Promise<void>;
  onEditStateChange?: (state: { dirty: boolean; busy: boolean }) => void;
  onOrderedPricingActiveChange?: (active: boolean) => void;
  segmentationDisabled?: boolean;
  focusField?: string;
}

interface OrderTermsDraft {
  plannedStartDate: string;
  serviceDays: string;
  serviceHoursPerDay: string;
  floorFeeNtd: string;
  startTime: string;
  endTime: string;
  endDayOffset: '0' | '1';
}

const REPLACEMENT_SERVICE_MODES = ['週休2日', '休周日', '休周六', '連續服務'] as const;

const TERMS_FIELD_LABELS: Record<keyof OrderTermsDraft, string> = {
  plannedStartDate: '開始日期',
  serviceDays: '服務天數',
  serviceHoursPerDay: '每日服務時數',
  floorFeeNtd: '樓層費總額',
  startTime: '開始時間',
  endTime: '結束時間',
  endDayOffset: '跨日',
};

function termsDraftValues(draft: OrderTermsDraft, hasDateDraft = false, choices?: OrderedPricingChoice[] | null) {
  return {
    ...Object.fromEntries(Object.entries(draft).map(([field, value]) => [TERMS_FIELD_LABELS[field as keyof OrderTermsDraft], value])),
    重新排班: hasDateDraft ? '已開始安排' : '',
    分段服務與計價: choices?.map((choice, i) => `方案 ${String.fromCharCode(65 + i)}：${choice.service_days} 天・每日 ${choice.daily_hours} 小時・${choice.identity_name}・客戶 ${choice.client?.covered ?? '原政策'}/${choice.client?.excess ?? '原政策'}・月嫂 ${choice.payroll?.covered ?? '原政策'}/${choice.payroll?.excess ?? '原政策'}`).join('；') ?? '',
  };
}

export const COMMON_SHIFT_PRESETS = [
  { label: '4h 上午 (09:00~13:00)', startTime: '09:00', endTime: '13:00', endDayOffset: '0' as const },
  { label: '4h 下午 (14:00~18:00)', startTime: '14:00', endTime: '18:00', endDayOffset: '0' as const },
  { label: '8h 早班 (08:00~16:30)', startTime: '08:00', endTime: '16:30', endDayOffset: '0' as const },
  { label: '8h (08:30~17:00)', startTime: '08:30', endTime: '17:00', endDayOffset: '0' as const },
] as const;

const EIGHT_HOUR_SHIFT_SPAN_MINUTES = 8.5 * 60;
const EIGHT_HOUR_SHIFT_BREAK_MINUTES = 30;

export const STANDARD_TIME_OPTIONS: readonly string[] = Array.from({ length: 48 }, (_, i) => {
  const h = String(Math.floor(i / 2)).padStart(2, '0');
  const m = i % 2 === 0 ? '00' : '30';
  return `${h}:${m}`;
});

export function getTimeOptions(currentValue?: string): readonly string[] {
  if (!currentValue || !/^\d{2}:\d{2}$/.test(currentValue)) {
    return STANDARD_TIME_OPTIONS;
  }
  if (STANDARD_TIME_OPTIONS.includes(currentValue)) {
    return STANDARD_TIME_OPTIONS;
  }
  return [...STANDARD_TIME_OPTIONS, currentValue].sort();
}

export function calculateDailyServiceHours(
  startTime: string,
  endTime: string,
  endDayOffset: '0' | '1',
): number | null {
  if (!/^\d{2}:\d{2}$/.test(startTime) || !/^\d{2}:\d{2}$/.test(endTime)) {
    return null;
  }
  const [startH, startM] = startTime.split(':').map(Number);
  const [endH, endM] = endTime.split(':').map(Number);
  if (
    startH < 0 || startH > 23 || startM < 0 || startM > 59 ||
    endH < 0 || endH > 23 || endM < 0 || endM > 59
  ) {
    return null;
  }
  const startMinutes = startH * 60 + startM;
  let endMinutes = endH * 60 + endM;
  if (endDayOffset === '1') {
    endMinutes += 24 * 60;
  }
  const diffMinutes = endMinutes - startMinutes;
  if (diffMinutes <= 0) {
    return null;
  }
  const serviceMinutes = diffMinutes === EIGHT_HOUR_SHIFT_SPAN_MINUTES
    ? diffMinutes - EIGHT_HOUR_SHIFT_BREAK_MINUTES
    : diffMinutes;
  const hours = serviceMinutes / 60;
  return Number.isInteger(hours * 2) && hours > 0 && hours <= 24 ? hours : null;
}

export function validateServiceTimeWindow(
  startTime: string,
  endTime: string,
  endDayOffset: '0' | '1',
): string | null {
  if (!startTime || !endTime) return null;
  if (!/^\d{2}:\d{2}$/.test(startTime) || !/^\d{2}:\d{2}$/.test(endTime)) {
    return '服務時段格式須為 HH:MM。';
  }
  const [startH, startM] = startTime.split(':').map(Number);
  const [endH, endM] = endTime.split(':').map(Number);
  if (
    startH < 0 || startH > 23 || startM < 0 || startM > 59 ||
    endH < 0 || endH > 23 || endM < 0 || endM > 59
  ) {
    return '服務時段時間數值無效。';
  }
  const startMinutes = startH * 60 + startM;
  let endMinutes = endH * 60 + endM;
  if (endDayOffset === '1') {
    endMinutes += 24 * 60;
  }
  const diffMinutes = endMinutes - startMinutes;
  if (diffMinutes <= 0) {
    return '每日結束時間須晚於開始時間；若為跨日服務，請將「結束時間是否跨日」設為隔日。';
  }
  if (diffMinutes > 24 * 60) {
    return '單日服務時數不可超過 24 小時。';
  }
  if (diffMinutes % 30 !== 0) {
    return `每日服務時數須以 0.5 小時為單位（目前計算為 ${(diffMinutes / 60).toFixed(2)} 小時）。`;
  }
  return null;
}

function draftFromQuery(query: OrderTerms): OrderTermsDraft {
  const startTime = query.terms.service_time.start_time?.slice(0, 5) ?? '';
  const endTime = query.terms.service_time.end_time?.slice(0, 5) ?? '';
  const endDayOffset = query.terms.service_time.end_day_offset === 1 ? '1' : '0';
  return {
    plannedStartDate: query.terms.planned_start_date,
    serviceDays: String(query.terms.service_days),
    serviceHoursPerDay: String(query.terms.service_hours_per_day),
    floorFeeNtd: String(query.terms.floor_fee_ntd),
    startTime,
    endTime,
    endDayOffset,
  };
}

const timeWithSeconds = (value: string) => value.length === 5 ? `${value}:00` : value;

function savedOrderedChoices(query: OrderTerms): OrderedPricingChoice[] | null {
  return query.terms.ordered_pricing_choices?.length ? query.terms.ordered_pricing_choices : null;
}

// Mirror ServiceTimeTerms.for_daily_hours: one shared start clock, each quota
// owns its duration. The first segment's end clock is legacy compatibility only.
function draftWithOrderedVolume(draft: OrderTermsDraft, choices: OrderedPricingChoice[]): OrderTermsDraft {
  const firstHours = choices[0]?.daily_hours ?? '';
  const result = { ...draft, serviceDays: String(orderedPlanSummary(choices).serviceDays), serviceHoursPerDay: String(firstHours) };
  if (!/^\d{2}:\d{2}$/.test(draft.startTime) || !(Number(firstHours) > 0 && Number(firstHours) <= 24)
    || !Number.isInteger(Number(firstHours) * 2)) return result;
  const [hour, minute] = draft.startTime.split(':').map(Number);
  const end = hour * 60 + minute + Number(firstHours) * 60;
  return { ...result, endTime: `${String(Math.floor(end % 1440 / 60)).padStart(2, '0')}:${String(end % 60).padStart(2, '0')}`,
    endDayOffset: end >= 1440 ? '1' : '0' };
}

function orderedQuotaMatches(terms: OrderTerms['terms']): boolean {
  const choices = terms.ordered_pricing_choices ?? [];
  const quotas = terms.service_day_quotas;
  if (!choices.length) return !quotas?.length;
  return terms.service_days === orderedPlanSummary(choices).serviceDays
    && Number(terms.service_hours_per_day) === Number(choices[0].daily_hours)
    && (quotas === undefined || (quotas.length === choices.length && quotas.every((quota, i) =>
      quota.service_days === choices[i].service_days && Number(quota.daily_hours) === Number(choices[i].daily_hours))));
}

// The GET map is a projection of verified financial source slices. A
// physical day is never a substitute for one contractual pricing day.
function adjustedSourcePrefix(query: OrderTerms, targetDays: number): { dates: string[] | null; allocation: Record<string, number>; reason: string | null } {
  const sources = query.adjusted_service_source_days;
  const unavailable = '既有拆分／合併服務日缺少完整原服務日對照，請先核對或還原後再調整。';
  const failure = (reason: string) => ({ dates: null, allocation: {}, reason });
  if (!sources || sources.length !== query.terms.service_days
    || sources.some((source, i) => i > 0 && source.source_date <= sources[i - 1].source_date)) return failure(unavailable);
  if (!Number.isInteger(targetDays) || targetDays < 1 || targetDays >= sources.length) {
    return failure('已調整的班表僅能縮短並保留完整原約定服務日；重新排班請先還原拆分／合併。');
  }
  const owners = new Map<string, { assignmentId: number; staffId: number }>();
  for (const assignment of query.assignments ?? []) {
    for (const date of assignment.service_dates ?? []) {
      if (owners.has(date)) return failure(unavailable);
      owners.set(date, { assignmentId: assignment.assignment_id, staffId: assignment.staff_id });
    }
  }
  const kept = new Set<string>();
  const removed = new Set<string>();
  const all = new Set<string>();
  for (const [index, source] of sources.entries()) {
    if (source.physical_days.reduce((hours, day) => hours + day.hours, 0) !== source.source_day_hours) return failure(unavailable);
    for (const day of source.physical_days) {
      const owner = owners.get(day.service_date);
      if (!owner || owner.assignmentId !== day.assignment_id || owner.staffId !== day.staff_id) return failure(unavailable);
      all.add(day.service_date);
      (index < targetDays ? kept : removed).add(day.service_date);
    }
  }
  if (all.size !== owners.size || !query.actual_start_date || !kept.has(query.actual_start_date)) return failure(unavailable);
  if ([...kept].some(date => removed.has(date))) {
    return failure('新約定天數會切開已合併的班次，請先還原該合併服務日後再縮短。');
  }
  const dates = [...kept].sort();
  const allocation = Object.fromEntries(dates.map(date => [date, owners.get(date)!.assignmentId]));
  if ((query.assignments ?? []).some(assignment => !dates.some(date => allocation[date] === assignment.assignment_id))) {
    return failure('每位原指派月嫂須保留至少一個實際服務日；請先核對原指派。');
  }
  return { dates, allocation, reason: null };
}

function shortenOrderedChoices(choices: OrderedPricingChoice[], targetDays: number) {
  let remaining = targetDays;
  return choices.flatMap(choice => {
    const count = Math.min(remaining, choice.service_days);
    remaining -= count;
    return count > 0 ? [{ ...choice, service_days: count }] : [];
  });
}

function readbackTermsDiffer(terms: OrderTerms['terms'], expected: OrderTermsApplyPayload['proposed_terms']) {
  if (!orderedQuotaMatches(terms) || orderedPlanSignature(terms.ordered_pricing_choices)
    !== orderedPlanSignature(expected.ordered_pricing_choices)) return true;
  return Object.entries(expected).some(([key, value]) => key === 'ordered_pricing_choices'
    ? false : key === 'service_time'
      ? Object.entries(value as Record<string, unknown>).some(([part, item]) => terms.service_time[part as keyof typeof terms.service_time] !== item)
      : terms[key as keyof Omit<typeof expected, 'ordered_pricing_choices'>] !== value);
}

function moneyAmount(value: unknown): number | null {
  const amount = value && typeof value === 'object' && 'amount' in value ? value.amount : null;
  return typeof amount === 'number' && Number.isSafeInteger(amount) ? amount : null;
}

function OrderedPlanPreviewTotals({ preview }: { preview: OrderTermsPreview }) {
  const stages = preview.client_finance_impact?.stage_plans;
  const amounts = Array.isArray(stages) ? stages.map(stage => moneyAmount(stage?.amount)) : null;
  const clientTotal = amounts && amounts.length && amounts.every(amount => amount !== null)
    ? amounts.reduce((sum: number, amount) => sum + (amount ?? 0), 0) : null;
  const payroll = preview.payroll_impact?.payroll;
  const staffTotal = payroll && typeof payroll === 'object' && 'total_payable' in payroll
    ? moneyAmount(payroll.total_payable) : null;
  if (clientTotal === null && staffTotal === null) return <p className="order-v2-drawer-note">正式預覽尚未提供帳務合計，請依已建立的帳務資料核對。</p>;
  return <dl className="order-terms-schedule-summary">
    {clientTotal !== null && <div><dt>客戶款項合計（正式預覽）</dt><dd>NT$ {clientTotal.toLocaleString('zh-TW')}</dd></div>}
    {staffTotal !== null && <div><dt>月嫂應付合計（正式預覽）</dt><dd>NT$ {staffTotal.toLocaleString('zh-TW')}</dd></div>}
  </dl>;
}

function errorMessage(error: unknown, fallback: string): string {
  return formatOrderMutationError(error, { friendlyMessage: conflictMessage(error) ?? undefined })
    ?? (error instanceof Error && error.message.trim() ? error.message.trim() : fallback);
}

function conflictMessage(error: unknown): string | null {
  if (typeof error !== 'object' || error === null || !('code' in error)) return null;
  const code = (error as { code?: unknown }).code;
  if (typeof code !== 'string') return null;
  if (code === 'scheduling_segments_required') {
    return '目前排班資料不完整，無法安全調整既有排班；本次未儲存任何變更。';
  }
  if (code === 'confirmed_service_dates_reconfirmation_required') {
    return '本案已有服務日期；變更服務天數前，請在本面板精算完整替代日期並填寫人員分配；本次未儲存任何變更。';
  }
  if (code === 'service_time_terms_required' || code === 'service_time_terms_incomplete') {
    return '缺少每日服務時段，這次沒有儲存。請補齊開始與結束時間，若隔天才結束，請將「結束時間是否跨日」設為「隔日」後再儲存。';
  }
  if (code === 'scheduling_reallocation_required') return '請填寫每個既有指派的新服務天數，合計須等於新合約天數，再重新檢查。';
  if (code === 'service_data_locked') return '服務條件已鎖定，本次未儲存；請保留已完成服務與帳務歷史。';
  if (code === 'service_started_replacement_blocked' || code === 'started_service_change_unlock_required') {
    return '服務已開始，本次未儲存。請重新讀取案件，若畫面提供「解除鎖定並修改」，請先解除再調整。';
  }
  if (code === 'started_service_change_unavailable') return '本案目前無法解除服務條件鎖定，請重新讀取案件確認狀態。';
  if (code === 'started_service_change_scope') return '本次解鎖可改總天數、每日時數、每日時段與服務日期，請恢復其他欄位後再預覽。';
  if (code === 'ordered_adjusted_shortening_requires_complete_source_days') return '請保留完整原約定服務日與原指派；若需切開既有合併班次，請先還原拆分／合併後再調整。';
  if (code === 'replacement_actual_start_conflict') return '新班表須包含原實際開始日，請核對月曆選取的日期。';
  if (code === 'replacement_assignment_dates_invalid') return '請分配所有服務日期，並為每個既有指派保留至少一天。';
  if (code === 'staff_occupancy_conflict') return '新班表與月嫂的既有檔期重疊。請檢查日期或時段後重新預覽。';
  if (code === 'actual_start_leave_outcome_conflict') return '新班表與既有請假或代班安排衝突。請核對原安排後再調整。';
  if (code === 'terms_impact_blocked') return '既有客戶帳務或月嫂薪資限制擋下變更。請先核對本案帳務，再重新預覽。';
  if (code === 'replacement_service_date_outside_selectable_range') return '替代日期超出可選期間，請重新精算日期並核對約定服務開始日。';
  if (code === 'stale_preview') {
    return '預覽已過期：正式資料已變更，請重新檢查條款變更後再套用。';
  }
  if (
    code.endsWith('_version_conflict')
    || code === 'client_finance_candidate_stale'
    || code === 'scheduling_lock_set_stale'
  ) {
    return '版本已變更：正式資料已更新，請重新檢查條款變更後再套用。';
  }
  return null;
}

function definiteTermsRejectionMessage(error: unknown): string | null {
  if (!isDefinitiveOrderMutationRejection(error)) return null;
  return formatOrderMutationError(error, { friendlyMessage: conflictMessage(error) ?? undefined });
}

export const OrderTermsMutationPanel: FC<OrderTermsMutationPanelProps> = (props) => {
  if (!props.fromRegistry) return <OrderTermsEditor key={props.caseNo} {...props} />;
  return <RegistryOrderTermsEditor key={props.caseNo} {...props} />;
};

const RegistryOrderTermsEditor: FC<OrderTermsMutationPanelProps> = ({ caseNo, query, ...editorProps }) => {
  const revision = [query.order_version, query.scheduling_version, query.scheduling_generation,
    query.client_finance_version, query.payroll_version, matchingPlanSyncRevision(query.matching_plan_sync)].join(':');
  const [loaded, setLoaded] = useState<{ revision: string; query: OrderTerms } | null>(null);
  const [failure, setFailure] = useState<{ revision: string; message: string } | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    void orderTermsMutationClient.query(caseNo, { signal: controller.signal }).then((result) => {
      if (controller.signal.aborted) return;
      setLoaded({ revision, query: result });
      setFailure(null);
    }).catch((caught) => {
      if (!controller.signal.aborted) {
        setFailure({ revision, message: errorMessage(caught, '無法讀取完整服務條件。') });
      }
    });
    return () => controller.abort();
  }, [caseNo, revision, attempt]);

  const error = failure?.revision === revision ? failure.message : null;
  const refreshing = loaded?.revision !== revision;
  return <>
    {error ? <div>
      <p role="alert">{error}</p>
      <button type="button" className="finance-btn-secondary" onClick={() => { setFailure(null); setAttempt((current) => current + 1); }}>重新讀取服務條件</button>
    </div> : refreshing && <p role="status">正在讀取服務條件…</p>}
    {loaded && <fieldset disabled={refreshing || error !== null} className="registry-terms-fieldset">
      <OrderTermsEditor {...editorProps} caseNo={caseNo} query={loaded.query} />
    </fieldset>}
  </>;
};

const OrderTermsEditor: FC<OrderTermsMutationPanelProps> = ({ caseNo, query, onObserved, onEditStateChange, onOrderedPricingActiveChange, segmentationDisabled, focusField }) => {
  const staffIdentity = useStaffIdentityLabels();
  const [draft, setDraft] = useState<OrderTermsDraft>(() => draftFromQuery(query));
  const [orderedChoices, setOrderedChoices] = useState<OrderedPricingChoice[] | null>(() => savedOrderedChoices(query));
  const ordinaryDraftBeforePlans = useRef<OrderTermsDraft | null>(null);
  const plansRef = useRef<HTMLDivElement>(null);
  const [preview, setPreview] = useState<OrderTermsPreview | null>(null);
  const [receipt, setReceipt] = useState<OrderTermsReceipt | null>(null);
  const [dateSyncResult, setDateSyncResult] = useState<{caseNo: string; orderVersion: number; result: MatchingPlanSync} | null>(null);
  const [readback, setReadback] = useState<OrderTerms | null>(null);
  const [reason, setReason] = useState('');
  const [ordinaryApplied, setOrdinaryApplied] = useState(false);
  const [editedReplacementDates, setReplacementDates] = useState<string[] | null>(null);
  const [serviceMode, setServiceMode] = useState<SchedulePrecisionRequest['service_mode'] | ''>(() => query.service_mode ?? '');
  const [calculatedSchedule, setCalculatedSchedule] = useState<{ key: string; dates?: string[]; error?: string } | null>(null);
  const [scheduleRetry, setScheduleRetry] = useState(0);
  const [detailsExpanded, setDetailsExpanded] = useState(false);
  const [allocations, setAllocations] = useState<Record<number, string>>({});
  const [matchingSyncBusy, setMatchingSyncBusy] = useState(false);
  const { requestLeave } = useUnsavedNavigation();
  const [status, setStatus] = useState<'idle' | 'previewing' | 'applying' | 'reading'>('idle');
  const [error, setError] = useState<string | null>(null);
  const submittedTarget = useRef<OrderTermsApplyPayload | null>(null);
  const pendingCommand = useRef<{ payload: OrderTermsApplyPayload; key?: string } | null>(null);
  const [outcomeUnknown, setOutcomeUnknown] = useState(false);
  const [floorCorrection, setFloorCorrection] = useState(false);
  const [startedServiceUnlocked, setStartedServiceUnlocked] = useState(false);
  const [replanDates, setReplanDates] = useState(false);
  const [dateAllocation, setDateAllocation] = useState<Record<string, number>>({});
  const [scheduleMonth, setScheduleMonth] = useState('');
  useEffect(() => { setFloorCorrection(false); }, [caseNo]);
  const mounted = useRef(false);
  const activeCase = useRef(caseNo);
  activeCase.current = caseNo;
  const previewGeneration = useRef(0);
  const previewAbort = useRef<AbortController | null>(null);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      previewGeneration.current += 1;
      previewAbort.current?.abort();
      previewAbort.current = null;
    };
  }, []);
  const currentQuery = readback ?? query;
  const queryRevision = [
    caseNo,
    query.order_version,
    query.scheduling_version,
    query.scheduling_generation,
    query.client_finance_version,
    query.payroll_version,
    matchingPlanSyncRevision(query.matching_plan_sync),
  ].join(':');
  const observedRevision = readback === null ? null : [
    readback.case_no,
    readback.order_version,
    readback.scheduling_version,
    readback.scheduling_generation,
    readback.client_finance_version,
    readback.payroll_version,
    matchingPlanSyncRevision(readback.matching_plan_sync),
  ].join(':');
  const previousQueryRevision = useRef(queryRevision);

  useEffect(() => {
    if (previousQueryRevision.current === queryRevision) return;
    const sameCase = previousQueryRevision.current.split(':')[0] === caseNo;
    if (sameCase && (pendingCommand.current || (receipt && !readback))) return;
    previousQueryRevision.current = queryRevision;
    previewGeneration.current += 1;
    previewAbort.current?.abort();
    previewAbort.current = null;
    if (queryRevision === observedRevision) return;
    pendingCommand.current = null;
    submittedTarget.current = null;
    setOutcomeUnknown(false);
    setStartedServiceUnlocked(false);
    setReplanDates(false);
    setDateAllocation({});
    setScheduleMonth('');
    setServiceMode(query.service_mode ?? '');
    setCalculatedSchedule(null);
    setDetailsExpanded(false);
    setReplacementDates(null);
    setAllocations({});
    setDraft(draftFromQuery(query));
    setOrderedChoices(savedOrderedChoices(query));
    ordinaryDraftBeforePlans.current = null;
    setPreview(null);
    setReceipt(null);
    setReadback(null);
    setReason('');
    setOrdinaryApplied(false);
    setError(null);
    setStatus('idle');
  }, [caseNo, query, queryRevision, observedRevision, receipt, readback]);

  const assignments = currentQuery.assignments ?? [];
  const persistedChoices = savedOrderedChoices(currentQuery);
  const orderedOptions = currentQuery.ordered_pricing_options ?? [];
  const segmented = orderedChoices !== null;
  const orderedPlansDirty = orderedPlanSignature(orderedChoices) !== orderedPlanSignature(persistedChoices);
  const incompleteSavedPlans = !orderedQuotaMatches(currentQuery.terms);
  const planValidationError = orderedChoices ? orderedPlanError(orderedChoices) : null;
  useEffect(() => {
    onOrderedPricingActiveChange?.(segmented || incompleteSavedPlans);
    return () => onOrderedPricingActiveChange?.(false);
  }, [segmented, incompleteSavedPlans, onOrderedPricingActiveChange]);
  useEffect(() => {
    if (focusField === 'continuous-service' || focusField === 'segmented-service') plansRef.current?.scrollIntoView?.({ block: 'start' });
  }, [caseNo, focusField, segmented]);

  const historicalTermsCorrection = currentQuery.historical_terms_correction_available === true;
  const dayCountChanged = Number(draft.serviceDays) !== currentQuery.terms.service_days;
  const dateTermsChanged = dayCountChanged || draft.plannedStartDate !== currentQuery.terms.planned_start_date;
  const needsReplacement = !historicalTermsCorrection && (
    (dateTermsChanged && (!!currentQuery.confirmed_service_dates?.length || !!assignments.length))
    || (startedServiceUnlocked && (replanDates || orderedPlansDirty))
  );
  const actualStart = currentQuery.actual_start_date;
  const targetDays = Number(draft.serviceDays);
  const dateInputsReady = /^\d{4}-\d{2}-\d{2}$/.test(draft.plannedStartDate)
    && Number.isInteger(targetDays) && targetDays > 0;
  const unstartedDateChange = !historicalTermsCorrection && !startedServiceUnlocked && dateTermsChanged
    && !currentQuery.service_quantity_lock_reason && !currentQuery.service_data_locked
    && currentQuery.floor_fee_correction_available !== true;
  // An older query without this field can still edit its unscheduled terms; the
  // current GET always supplies a normalized mode or explicit null.
  const scheduleModeRequired = unstartedDateChange
    && (needsReplacement || currentQuery.service_mode !== undefined || serviceMode !== '');
  const scheduleKey = unstartedDateChange && dateInputsReady && serviceMode
    ? JSON.stringify([caseNo, currentQuery.order_version, currentQuery.scheduling_version,
      draft.plannedStartDate, targetDays, serviceMode, scheduleRetry])
    : null;
  const automaticDates = scheduleKey && calculatedSchedule?.key === scheduleKey
    ? calculatedSchedule.dates ?? null : null;
  const automaticError = scheduleKey && calculatedSchedule?.key === scheduleKey
    ? calculatedSchedule.error ?? null : null;
  const automaticLoading = !!scheduleKey && !automaticDates && !automaticError;

  useEffect(() => {
    if (!scheduleKey || !serviceMode) return;
    const controller = new AbortController();
    const request = { case_no: caseNo, actual_start_date: draft.plannedStartDate,
      target_service_days: targetDays, service_mode: serviceMode };
    void schedulePrecisionClient.calculate(request, { signal: controller.signal }).then((result) => {
      if (controller.signal.aborted) return;
      const dates = result.day_by_day.filter(day => day.is_work_day).map(day => day.date);
      if (dates.length !== targetDays || dates.some((date, index) => index > 0 && date <= dates[index - 1])) {
        throw new Error('替代日期未達約定服務天數，請調整條件。');
      }
      setCalculatedSchedule({ key: scheduleKey, dates });
    }).catch((caught) => {
      if (!controller.signal.aborted) {
        setCalculatedSchedule({ key: scheduleKey, error: errorMessage(caught, '替代日期精算失敗。') });
      }
    });
    return () => controller.abort();
  }, [scheduleKey, caseNo, draft.plannedStartDate, targetDays, serviceMode]);
  const startedDateRangeReady = !!actualStart && Number.isInteger(targetDays) && targetDays > 0;
  const currentAssignmentDates = assignments.flatMap(assignment => assignment.service_dates ?? []).sort();
  const currentServiceDates = currentAssignmentDates.length ? currentAssignmentDates : currentQuery.confirmed_service_dates ?? [];
  const latestCurrentServiceDate = currentServiceDates.reduce((latest, date) => date > latest ? date : latest, '');
  const lastSelectableDate = startedDateRangeReady
    ? new Date(Math.min(Date.parse('9999-12-31'), Math.max(
      Date.parse(actualStart) + (targetDays * 4 + 30) * 86_400_000,
      Date.parse(latestCurrentServiceDate || actualStart),
    ))).toISOString().slice(0, 10)
    : '';
  const adjustedSourceMode = startedServiceUnlocked && segmented && (
    currentQuery.adjusted_service_source_days_required === true || currentQuery.adjusted_service_source_days != null
    || (currentAssignmentDates.length > 0 && currentAssignmentDates.length !== currentQuery.terms.service_days)
  );
  const sourcePrefix = adjustedSourceMode ? adjustedSourcePrefix(currentQuery, targetDays) : null;
  const replacementDates = !startedServiceUnlocked ? automaticDates : sourcePrefix ? sourcePrefix.dates : editedReplacementDates ?? (needsReplacement && startedDateRangeReady
    ? Array.from(new Set([actualStart, ...currentServiceDates.filter(date => date >= actualStart && date <= lastSelectableDate)]))
      .slice(0, targetDays)
    : null);
  const currentDateAllocation = assignments.length === 1
    ? Object.fromEntries((replacementDates ?? []).map(date => [date, assignments[0].assignment_id]))
    : Object.fromEntries(assignments.flatMap(assignment => (assignment.service_dates ?? [])
      .map(date => [date, assignment.assignment_id])));
  const effectiveAllocation = sourcePrefix ? sourcePrefix.allocation : { ...currentDateAllocation, ...dateAllocation };
  const datesForAssignment = (id: number) => (replacementDates ?? []).filter(date => effectiveAllocation[date] === id);
  const allocationDays = (assignment: typeof assignments[number]) => assignments.length === 1
    ? targetDays : Number(allocations[assignment.assignment_id] ?? assignment.service_days);
  const allocatedDays = assignments.reduce((sum, assignment) => sum + (allocationDays(assignment) || 0), 0);
  const allocationReady = assignments.every(assignment => Number.isInteger(allocationDays(assignment))
    && allocationDays(assignment) > 0) && (!assignments.length || allocatedDays === targetDays);

  const updateDraft = <K extends keyof OrderTermsDraft>(key: K, value: OrderTermsDraft[K]) => {
    if (key === 'plannedStartDate' || key === 'serviceDays') {
      setReplacementDates(null);
      setCalculatedSchedule(null);
      setDateAllocation({});
      setScheduleMonth('');
    }
    if (key === 'startTime' || key === 'endTime' || key === 'endDayOffset' || key === 'floorFeeNtd') {
      setDetailsExpanded(true);
    }
    setDraft((current) => {
      const next = { ...current, [key]: value };
      if (orderedChoices && key === 'startTime') {
        if (!next.startTime) return { ...next, endTime: '', endDayOffset: '0' };
        return draftWithOrderedVolume(next, orderedChoices);
      }
      return next;
    });
    setPreview(null);
    setReceipt(null);
    setError(null);
  };

  const updateOrderedChoices = (choices: OrderedPricingChoice[]) => {
    const previousDays = Number(draft.serviceDays);
    if (orderedPlanSummary(choices).serviceDays !== previousDays) {
      setReplacementDates(null);
      setCalculatedSchedule(null);
      setDateAllocation({});
      setScheduleMonth('');
    }
    setOrderedChoices(choices);
    // Don't rewrite an existing shared clock for a fee, identity or day-count
    // edit that leaves the first quota duration intact.
    setDraft(current => Number(current.serviceHoursPerDay) === Number(choices[0]?.daily_hours)
      ? { ...current, serviceDays: String(orderedPlanSummary(choices).serviceDays) }
      : draftWithOrderedVolume(current, choices));
    setPreview(null);
    setReceipt(null);
    setError(null);
  };

  const beginOrderedChoices = () => {
    if (!orderedOptions.length || incompleteSavedPlans) return;
    ordinaryDraftBeforePlans.current = { ...draft };
    const option = orderedOptions[0];
    updateOrderedChoices([choiceForOption(option, Number(draft.serviceDays), draft.serviceHoursPerDay)]);
    setDraft(current => draftWithOrderedVolume(current, [
      choiceForOption(option, Number(draft.serviceDays), draft.serviceHoursPerDay),
    ]));
  };

  const cancelOrderedChoices = () => {
    const original = savedOrderedChoices(currentQuery);
    const baseline = ordinaryDraftBeforePlans.current ?? draftFromQuery(currentQuery);
    setOrderedChoices(original);
    if (original) setDraft(current => draftWithOrderedVolume(current, original));
    else setDraft(current => ({
      ...current, serviceDays: baseline.serviceDays, serviceHoursPerDay: baseline.serviceHoursPerDay,
      startTime: baseline.startTime, endTime: baseline.endTime, endDayOffset: baseline.endDayOffset,
    }));
    ordinaryDraftBeforePlans.current = null;
    setReplacementDates(null); setCalculatedSchedule(null); setDateAllocation({}); setScheduleMonth('');
    setPreview(null); setReceipt(null); setError(null);
  };

  const [showShiftTemplates, setShowShiftTemplates] = useState(false);
  const isPresetActive = (preset: typeof COMMON_SHIFT_PRESETS[number]) => (
    draft.startTime === preset.startTime
    && draft.endTime === preset.endTime
    && draft.endDayOffset === preset.endDayOffset
    && Number(draft.serviceHoursPerDay) === calculateDailyServiceHours(preset.startTime, preset.endTime, preset.endDayOffset)
  );

  const applyPreset = (preset: { startTime: string; endTime: string; endDayOffset: '0' | '1' }) => {
    if (orderedChoices) {
      const duration = calculateDailyServiceHours(preset.startTime, preset.endTime, preset.endDayOffset);
      if (duration === null) return;
      const next = orderedChoices.map((choice, i) => i === 0 ? { ...choice, daily_hours: String(duration) } : choice);
      setOrderedChoices(next);
      setDraft(current => draftWithOrderedVolume({ ...current, startTime: preset.startTime }, next));
      setPreview(null); setReceipt(null); setError(null);
      return;
    }
    setDraft((current) => {
      const calculated = calculateDailyServiceHours(preset.startTime, preset.endTime, preset.endDayOffset);
      return {
        ...current,
        startTime: preset.startTime,
        endTime: preset.endTime,
        endDayOffset: preset.endDayOffset,
        serviceHoursPerDay: calculated !== null ? String(calculated) : current.serviceHoursPerDay,
      };
    });
    setPreview(null);
    setReceipt(null);
    setError(null);
  };

  const serviceTimeUnchanged = draft.startTime === (currentQuery.terms.service_time.start_time?.slice(0, 5) ?? '')
    && draft.endTime === (currentQuery.terms.service_time.end_time?.slice(0, 5) ?? '')
    && Number(draft.endDayOffset) === (currentQuery.terms.service_time.end_day_offset ?? 0);

  const termsDirty = orderedPlansDirty || Object.entries(draft).some(([field, value]) => value !== draftFromQuery(currentQuery)[field as keyof OrderTermsDraft]);
  const hasDateDraft = startedServiceUnlocked && needsReplacement && !!replacementDates;
  useEffect(() => {
    onEditStateChange?.({ dirty: termsDirty || hasDateDraft, busy: status !== 'idle' || matchingSyncBusy });
  }, [termsDirty, hasDateDraft, status, matchingSyncBusy, onEditStateChange]);

  const proposedTermsPayload = (dates = replacementDates) => ({
    ...(floorCorrection ? { floor_fee_correction: true } : {}),
    ...(startedServiceUnlocked ? { allow_started_service_change: true } : {}),
    ...(needsReplacement && dates ? {
      replacement_service_dates: dates,
      replacement_allocations: assignments.map((assignment) => {
        const { assignment_id } = assignment;
        if (startedServiceUnlocked) {
          const selected = datesForAssignment(assignment_id);
          return { assignment_id, service_days: selected.length, service_dates: selected };
        }
        return { assignment_id, service_days: allocationDays(assignment) };
      }),
    } : {}),
    proposed_terms: {
      planned_start_date: draft.plannedStartDate,
      service_days: Number(draft.serviceDays),
      service_hours_per_day: Number(draft.serviceHoursPerDay),
      requires_cooking: currentQuery.terms.requires_cooking,
      ...(orderedChoices ? { ordered_pricing_choices: orderedChoices } : {}),
      floor_fee_ntd: Number(draft.floorFeeNtd),
      service_time: serviceTimeUnchanged ? currentQuery.terms.service_time : {
        start_time: draft.startTime ? timeWithSeconds(draft.startTime) : null,
        end_time: draft.endTime ? timeWithSeconds(draft.endTime) : null,
        end_day_offset: draft.startTime && draft.endTime ? Number(draft.endDayOffset) : null,
      },
    },
  });

  const timeValidationError = validateServiceTimeWindow(draft.startTime, draft.endTime, draft.endDayOffset);
  const suggestedHours = calculateDailyServiceHours(draft.startTime, draft.endTime, draft.endDayOffset);

  const draftReady = /^\d{4}-\d{2}-\d{2}$/.test(draft.plannedStartDate)
    && Number.isInteger(Number(draft.serviceDays))
    && Number(draft.serviceDays) > 0
    && Number.isInteger(Number(draft.serviceHoursPerDay) * 2)
    && Number(draft.serviceHoursPerDay) > 0
    && Number(draft.serviceHoursPerDay) <= 24
    && Number.isInteger(Number(draft.floorFeeNtd))
    && Number(draft.floorFeeNtd) >= 0
    && ((!draft.startTime && !draft.endTime)
      || (/^\d{2}:\d{2}$/.test(draft.startTime) && /^\d{2}:\d{2}$/.test(draft.endTime)))
    && timeValidationError === null;
  const replacementReady = !needsReplacement || (startedServiceUnlocked
    ? (sourcePrefix ? sourcePrefix.reason === null : replacementDates?.length === targetDays) && !!replacementDates && replacementDates.every(date => effectiveAllocation[date] !== undefined)
      && assignments.every(assignment => datesForAssignment(assignment.assignment_id).length > 0)
    : automaticDates !== null && allocationReady);
  const savingLocked = matchingSyncBusy || status !== 'idle' || (receipt !== null && readback === null) || outcomeUnknown;
  const closedService = !historicalTermsCorrection
    && (currentQuery.service_data_locked || currentQuery.floor_fee_correction_available === true);
  const locked = closedService || savingLocked;
  const submitLocked = savingLocked || closedService;
  const lockReason = historicalTermsCorrection ? null : currentQuery.service_quantity_lock_reason;
  const quantityLocked = locked || (lockReason === 'service_started' && !startedServiceUnlocked);
  const replacementLocked = quantityLocked || lockReason === 'service_started_replacement_blocked';
  const planFieldsLocked = replacementLocked || adjustedSourceMode || historicalTermsCorrection || floorCorrection || !!segmentationDisabled || incompleteSavedPlans;
  const sharedShiftLocked = quantityLocked || (segmented && (planFieldsLocked || !orderedOptions.length));
  const startedChangeReady = !startedServiceUnlocked || termsDirty || needsReplacement;

  const detailsValidationError = timeValidationError !== null || !!draft.startTime !== !!draft.endTime
    || !Number.isInteger(Number(draft.floorFeeNtd)) || Number(draft.floorFeeNtd) < 0
    || !!error && /時段|開始與結束時間|樓層費|樓層加給/.test(error);
  const showDetails = detailsExpanded || detailsValidationError || floorCorrection;
  const disabledReason = (floorCorrection ? savingLocked : submitLocked) ? (
    savingLocked ? '請先完成目前的提交與正式回讀。' : '本案服務已完成，僅能依更正流程調整樓層費。'
  ) : incompleteSavedPlans ? '既有服務方案與條款不一致；請重新讀取正式資料，勿以單一時數保存。'
    : planValidationError ? planValidationError
    : orderedPlansDirty && planFieldsLocked && (!adjustedSourceMode || !!segmentationDisabled || replacementLocked || historicalTermsCorrection || floorCorrection) ? '目前案件狀態不允許調整分段方案。'
    : !draftReady ? (timeValidationError
    ?? (!draft.plannedStartDate ? '請填寫約定服務開始日。'
      : !Number.isInteger(targetDays) || targetDays <= 0 ? '總服務天數須為大於零的整數。'
      : !!draft.startTime !== !!draft.endTime ? '請補齊每日開始與結束時間。'
      : '請核對每日時數、樓層加給或服務時段。'))
    : needsReplacement && replacementLocked ? '本案目前無法重新排班，請核對服務狀態。'
    : scheduleModeRequired && !serviceMode ? '本案尚未設定排休方式，請先選擇。'
    : automaticError ? automaticError
    : scheduleModeRequired && !automaticDates ? '正在試算新服務日期…'
    : needsReplacement && !startedServiceUnlocked && !allocationReady
      ? `月嫂分配天數合計須為 ${targetDays} 天（目前 ${allocatedDays} 天），每位月嫂至少一天。`
    : adjustedSourceMode && !serviceTimeUnchanged ? '保留既有拆分／合併服務日時不得變更原時段；請先還原原安排。'
    : adjustedSourceMode && sourcePrefix?.reason ? sourcePrefix.reason
    : needsReplacement && !replacementReady
      ? `請選滿 ${targetDays} 個服務日並完成月嫂分配。`
    : !startedChangeReady || (!termsDirty && !hasDateDraft)
      ? '尚未修改任何條件。'
    : null;

  const observeReceipt = async (nextReceipt: OrderTermsReceipt) => {
    setStatus('reading'); setError(null);
    try {
      const refreshed = await orderTermsMutationClient.query(caseNo);
      if (!mounted.current || activeCase.current !== caseNo) return;
      if (refreshed.case_no !== caseNo || refreshed.order_version < nextReceipt.order_version
        || refreshed.scheduling_version < nextReceipt.scheduling_version
        || (nextReceipt.client_finance_version !== null
          && (refreshed.client_finance_version === null
            || refreshed.client_finance_version < nextReceipt.client_finance_version))
        || (nextReceipt.payroll_version !== null
          && (refreshed.payroll_version === null
            || refreshed.payroll_version < nextReceipt.payroll_version))) throw new Error('條款回讀案件識別或版本與收據不一致。');
      const target = submittedTarget.current;
      if (target && refreshed.order_version === nextReceipt.order_version) {
        const expected = target.proposed_terms;
        const termsDiffer = readbackTermsDiffer(refreshed.terms, expected);
        const datesDiffer = target.replacement_service_dates
          && JSON.stringify(refreshed.confirmed_service_dates) !== JSON.stringify(target.replacement_service_dates);
        const assignmentsDiffer = target.allow_started_service_change && target.replacement_allocations?.some(
          (allocation, index) => JSON.stringify(refreshed.assignments?.[index]?.service_dates) !== JSON.stringify(allocation.service_dates),
        );
        if (termsDiffer || datesDiffer || assignmentsDiffer) throw new Error('正式讀回內容與已提交條款／排班不一致。');
      }
      await onObserved?.();
      if (!mounted.current || activeCase.current !== caseNo) return;
      setReadback(refreshed); setDraft(draftFromQuery(refreshed)); setReplacementDates(null);
      setOrderedChoices(savedOrderedChoices(refreshed));
      ordinaryDraftBeforePlans.current = null;
      setServiceMode(refreshed.service_mode ?? '');
      setCalculatedSchedule(null);
      setAllocations({});
      setFloorCorrection(false);
      setStartedServiceUnlocked(false);
      setReplanDates(false);
    } catch (caught) { if (mounted.current && activeCase.current === caseNo) setError(`條款已套用，但正式回讀失敗：${errorMessage(caught, '無法重新取得訂單條款。')}`); }
    finally { if (mounted.current && activeCase.current === caseNo) setStatus('idle'); }
  };

  const previewTerms = async () => {
    if (disabledReason !== null) return;
    const generation = ++previewGeneration.current;
    previewAbort.current?.abort();
    const controller = new AbortController();
    previewAbort.current = controller;
    const isCurrentPreview = () => (
      mounted.current
      && previewGeneration.current === generation
      && previewAbort.current === controller
    );
    setStatus('previewing');
    setError(null);
    setReceipt(null);
    setOrdinaryApplied(false);
    try {
      const proposedPayload = proposedTermsPayload();
      const nextPreview = await orderTermsMutationClient.preview(caseNo, proposedPayload, { signal: controller.signal });
      if (!isCurrentPreview()) return;
      if (orderedChoices && (!orderedQuotaMatches(nextPreview.after)
        || orderedPlanSignature(nextPreview.after.ordered_pricing_choices) !== orderedPlanSignature(orderedChoices))) {
        throw new Error('正式預覽未保留完整服務方案；本次未儲存，請重新核對。');
      }
      setPreview(nextPreview);
      if (!startedServiceUnlocked && !orderedPlansDirty) await applyTerms(nextPreview, proposedPayload);
    } catch (caught) {
      if (!isCurrentPreview() || controller.signal.aborted) return;
      setPreview(null);
      setError(definiteTermsRejectionMessage(caught) ?? errorMessage(caught, '無法檢查訂單條款變更影響。'));
    } finally {
      if (isCurrentPreview()) {
        previewAbort.current = null;
        setStatus('idle');
      }
    }
  };

  const applyTerms = async (calculatedPreview = preview, proposedPayload = proposedTermsPayload()) => {
    const preview = calculatedPreview;
    if (!preview || (closedService && !proposedPayload.floor_fee_correction)) return;
    const recovering = outcomeUnknown && pendingCommand.current !== null;
    setStatus('applying');
    setError(null);
    setReadback(null);
    try {
      if (pendingCommand.current === null) {
        const payload: OrderTermsApplyPayload = {
          ...proposedPayload,
          expected_order_version: preview.order_version,
          expected_scheduling_version: preview.scheduling_version,
          expected_client_finance_version: preview.client_finance_version,
          expected_payroll_version: preview.payroll_version,
          preview_fingerprint: preview.preview_fingerprint,
          requires_formal_apply: preview.requires_formal_apply,
          ...(preview.requires_formal_apply ? { reason: reason.trim() } : {}),
        };
        pendingCommand.current = {
          payload,
          ...(preview.requires_formal_apply
            ? { key: `orders-terms-ui-${caseNo}-${crypto.randomUUID()}` }
            : {}),
        };
      }
      const command = pendingCommand.current;
      submittedTarget.current = command.payload;
      const nextReceipt = await orderTermsMutationClient.apply(
        caseNo,
        command.payload,
        command.key ? { idempotencyKey: command.key } : {},
      );
      if (!mounted.current || activeCase.current !== caseNo) return;
      pendingCommand.current = null; setOutcomeUnknown(false);
      setReceipt(nextReceipt);
      setStartedServiceUnlocked(false);
      setOrdinaryApplied(!command.payload.requires_formal_apply);
      setPreview(null);
      setReason('');
      await observeReceipt(nextReceipt);
    } catch (caught) {
      if (!mounted.current || activeCase.current !== caseNo) return;
      const conflict = definiteTermsRejectionMessage(caught);
      if (conflict && recovering) {
        setError(`${conflict} 原操作結果仍未確認；請保留同一筆提交並重新讀取正式條款。`);
      } else if (conflict) {
        pendingCommand.current = null; setOutcomeUnknown(false);
        setPreview(null);
        setError(conflict);
      } else if (pendingCommand.current?.payload.requires_formal_apply === false) {
        const target = pendingCommand.current.payload;
        pendingCommand.current = null;
        setOutcomeUnknown(false);
        setPreview(null);
        setReason('');
        try {
          const refreshed = await orderTermsMutationClient.query(caseNo);
          if (!mounted.current || activeCase.current !== caseNo) return;
          const expected = target.proposed_terms;
          const termsDiffer = readbackTermsDiffer(refreshed.terms, expected);
          if (refreshed.case_no !== caseNo || refreshed.order_version <= target.expected_order_version || termsDiffer) {
            throw new Error('目前正式資料尚未反映本次變更。');
          }
          setReadback(refreshed);
          setDraft(draftFromQuery(refreshed));
          setOrderedChoices(savedOrderedChoices(refreshed));
          ordinaryDraftBeforePlans.current = null;
          setReplacementDates(null);
          setServiceMode(refreshed.service_mode ?? '');
          setCalculatedSchedule(null);
          setAllocations({});
          setOrdinaryApplied(true);
          onObserved?.();
        } catch (readError) {
          if (mounted.current && activeCase.current === caseNo) {
            setOrdinaryApplied(false);
            setError(`送出結果尚未確認；已停止自動重送，請先重新整理正式資料：${errorMessage(readError, '無法重新取得訂單條款。')}`);
          }
        }
      } else {
        setOutcomeUnknown(true);
        setError(`送出結果尚未確認。你可以重播同一筆提交，或離開後重新開啟案件核對已儲存的條款。${errorMessage(caught, '無法確認套用訂單條款。')}`);
      }
    } finally {
      if (mounted.current && activeCase.current === caseNo) setStatus('idle');
    }
  };
  useUnsavedDraft('訂單條件', termsDraftValues(draft, hasDateDraft, orderedChoices),
    { baseline: termsDraftValues(draftFromQuery(currentQuery), false, persistedChoices), busy: status !== 'idle' || matchingSyncBusy });

  return (
    <section className="order-v2-drawer-section order-terms-editor" aria-labelledby="order-v2-terms-mutation-heading">
      <h3 id="order-v2-terms-mutation-heading">預覽與儲存服務條件</h3>
      <p className="order-v2-drawer-note">{historicalTermsCorrection
        ? '儲存後會依更正的服務條件重新計算帳務。'
        : '調整服務條件後即可儲存。調整日期或總天數時，預設沿用案件原排休方式，自動試算服務日期。'}</p>
      <MatchingPlanSyncNotice key={caseNo} caseNo={caseNo} orderVersion={currentQuery.order_version}
        sync={currentQuery.matching_plan_sync} applyResult={receipt?.matching_plan_sync ?? (dateSyncResult?.caseNo === caseNo && dateSyncResult.orderVersion === currentQuery.order_version
          && dateSyncResult.result.plan_id === currentQuery.matching_plan_sync?.plan_id && dateSyncResult.result.plan_version === currentQuery.matching_plan_sync?.plan_version
          ? dateSyncResult.result : null)}
        disabled={savingLocked || termsDirty || hasDateDraft}
        onBusyChange={setMatchingSyncBusy}
        onRefreshed={async (refreshed, result) => {
          if (!mounted.current || activeCase.current !== caseNo) return;
          setReadback(refreshed); setReceipt(null); setPreview(null);
          setDateSyncResult({caseNo, orderVersion: refreshed.order_version, result});
          await onObserved?.();
        }}
        onOpenServiceDates={() => requestLeave(() => { window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(caseNo)}&work=service`; })}
        onOpenIntake={() => requestLeave(() => { window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(caseNo)}&work=intake`; })}
        onOpenContracts={() => requestLeave(() => { window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(caseNo)}&work=contracts`; })}
        onOpenMatching={() => requestLeave(() => { window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(caseNo)}&work=recommendation`; })} />
      <p className="order-v2-drawer-note">原條件：{currentQuery.terms.service_days} 天・{persistedChoices ? `分段合計 ${orderedPlanSummary(persistedChoices).serviceHours} 小時` : `每日 ${currentQuery.terms.service_hours_per_day} 小時`}・{currentQuery.service_mode ?? '排休尚未設定'}</p>
      {closedService && (
        <div><p role="status">目前鎖定原因：本案服務已完成。漏填或誤填樓層費可正式更正，差額由帳務承接。</p>
          {!floorCorrection && <button type="button" disabled={savingLocked} onClick={()=>{setDraft(draftFromQuery(currentQuery));setOrderedChoices(persistedChoices);setFloorCorrection(true);}}>更正結案樓層費</button>}
          <p className="order-v2-drawer-note" style={{ marginTop: '6px' }}>
            本案已建立的待退款可在案件帳務查閱。
          </p>
        </div>
      )}
      {!closedService && lockReason && (
        <div>
          <p className="order-terms-lock-status" role="status">{lockReason === 'service_started_replacement_blocked'
            ? '目前鎖定原因：本案已開始服務，目前案件狀態限制全案重新排班。'
            : startedServiceUnlocked
            ? '本次已解除鎖定。調整條件後請先預覽，再確認儲存。'
            : '目前鎖定原因：本案已開始服務，總天數、每日時數與時段目前鎖定。'}</p>
          {lockReason === 'service_started' ? <>
            <p className="order-v2-drawer-note">新條件會套用到全案，包含已服務日期的有效排班與統計，並可能重算客戶應付和月嫂薪資。請先確認本案適合整案調整。</p>
            <button type="button" disabled={savingLocked} onClick={() => {
              setDraft(draftFromQuery(currentQuery));
              setOrderedChoices(persistedChoices);
              ordinaryDraftBeforePlans.current = null;
              setStartedServiceUnlocked(!startedServiceUnlocked);
              setReplacementDates(null);
              setReplanDates(false);
              setDateAllocation({});
              setScheduleMonth('');
              setAllocations({});
              setServiceMode(currentQuery.service_mode ?? '');
              setCalculatedSchedule(null);
              setPreview(null);
              setReason('');
              setError(null);
            }}>{startedServiceUnlocked ? '取消本次解鎖' : '解除鎖定並修改'}</button>
          </> : <p className="order-v2-drawer-note">此案件狀態無法在這裡解除鎖定。請先核對案件目前的服務狀態。</p>}
        </div>
      )}

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '10px' }}>
        <label>約定服務開始日
          <input aria-label="約定服務開始日" type="date" value={draft.plannedStartDate} disabled={locked || lockReason === 'service_started'} onChange={(event) => updateDraft('plannedStartDate', event.target.value)} />
        </label>
        {adjustedSourceMode && <label>總服務天數（原約定）
          <input aria-label="服務天數" type="number" min="1" max={currentQuery.terms.service_days} value={draft.serviceDays}
            disabled={replacementLocked || !!segmentationDisabled || incompleteSavedPlans || !currentQuery.adjusted_service_source_days?.length}
            onChange={event => {
              const value = event.target.value;
              const days = Number(value);
              setDraft(current => ({ ...current, serviceDays: value }));
              setOrderedChoices(persistedChoices && Number.isInteger(days) && days > 0 && days <= currentQuery.terms.service_days
                ? shortenOrderedChoices(persistedChoices, days) : persistedChoices);
              setPreview(null); setReceipt(null); setError(null);
            }} />
        </label>}
        {!segmented && <>
        <label>總服務天數
          <input aria-label="服務天數" type="number" min="1" value={draft.serviceDays} disabled={quantityLocked} onChange={(event) => updateDraft('serviceDays', event.target.value)} />
        </label>
        <label>每日服務時數
          <input
            aria-label="每日服務時數"
            type="number"
            min="0.5"
            max="24"
            step="0.5"
            value={draft.serviceHoursPerDay}
            disabled={quantityLocked}
            aria-describedby="terms-hours-help"
            onChange={(event) => updateDraft('serviceHoursPerDay', event.target.value)}
          />
        </label>
        </>}
        <div style={{ gridColumn: 'span 2', display: 'flex', flexDirection: 'column', gap: '6px', padding: '10px 12px', background: '#faf6f0', borderRadius: '8px', border: '1px solid #ebdcd0', marginTop: '4px' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '6px' }}>
            <span style={{ fontSize: '0.82rem', fontWeight: 600, color: '#6d4c3d' }}>常用班次快捷填入：</span>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
              <button type="button" className="btn-secondary-action order-shift-preset" disabled={sharedShiftLocked} onClick={() => setShowShiftTemplates(true)}>
                自訂模板
              </button>
              {showShiftTemplates && <SharedShiftTemplatesDialog
                locked={sharedShiftLocked}
                validateWindow={validateServiceTimeWindow}
                onClose={() => setShowShiftTemplates(false)}
                onApply={item => {
                  if (!sharedShiftLocked) applyPreset({
                    startTime: item.start_time,
                    endTime: item.end_time,
                    endDayOffset: item.end_day_offset ? '1' : '0',
                  });
                }}
              />}
              {COMMON_SHIFT_PRESETS.map((preset) => (
                <button
                  key={preset.label}
                  type="button"
                  disabled={sharedShiftLocked}
                  className="btn-secondary-action order-shift-preset"
                  aria-pressed={isPresetActive(preset)}
                  style={{
                    fontSize: '0.78rem',
                    padding: '3px 8px',
                    borderRadius: '4px',
                    fontWeight: isPresetActive(preset) ? 600 : 400,
                    cursor: quantityLocked ? 'not-allowed' : 'pointer',
                  }}
                  onClick={() => applyPreset(preset)}
                >
                  {segmented ? preset.label.replace(/~[^)]+/, ' 起') : preset.label}
                </button>
              ))}
            </div>
          </div>
        </div>

      </div>
      <div ref={plansRef}>
        {segmented && orderedChoices ? <OrderedServicePlanFields choices={orderedChoices} options={orderedOptions}
          disabled={planFieldsLocked} canCancel={orderedPlansDirty} onChange={updateOrderedChoices} onCancel={cancelOrderedChoices} />
          : orderedOptions.length > 0 && !incompleteSavedPlans && <div className="order-terms-segment-actions">
            <button type="button" className="btn-secondary-action order-shift-preset" disabled={planFieldsLocked || !draftReady} onClick={beginOrderedChoices}>編輯服務方案</button>
          </div>}
        {incompleteSavedPlans && <p role="alert">既有分段服務資料尚未完整讀取，請重新讀取案件後再儲存。</p>}
      </div>
      <div className="order-terms-details">
        <div className="order-terms-details-summary">
          <div>
            <strong>時段、樓層加給與變更原因</strong>
            <p>{draft.startTime && draft.endTime
              ? `${draft.startTime}–${draft.endTime}（${draft.endDayOffset === '1' ? '隔日' : '同日'}）`
              : '未設定完整時段'}｜樓層加給 NT$ {Number(draft.floorFeeNtd).toLocaleString('zh-TW')}</p>
          </div>
          <button type="button" className="finance-btn-secondary" aria-expanded={showDetails}
            aria-controls="order-terms-details-fields" onClick={() => setDetailsExpanded(!showDetails)}>
            {showDetails ? '收合調整' : '展開調整'}
          </button>
        </div>
        <div id="order-terms-details-fields" hidden={!showDetails} className="order-terms-details-fields">
          <label>每日開始時間
            <select
              aria-label="每日開始時間"
              value={draft.startTime}
              disabled={sharedShiftLocked}
              onChange={(event) => updateDraft('startTime', event.target.value)}
            >
              <option value="">請選擇開始時間</option>
              {getTimeOptions(draft.startTime).map((time) => (
                <option key={time} value={time}>{time}</option>
              ))}
            </select>
          </label>
          <label>每日結束時間
            <select
              aria-label="每日結束時間"
              value={draft.endTime}
              disabled={sharedShiftLocked || segmented}
              onChange={(event) => updateDraft('endTime', event.target.value)}
            >
              <option value="">請選擇結束時間</option>
              {getTimeOptions(draft.endTime).map((time) => (
                <option key={time} value={time}>{time}</option>
              ))}
            </select>
          </label>
          <label>結束時間是否跨日
            <select aria-label="結束時間是否跨日" value={draft.endDayOffset} disabled={sharedShiftLocked || segmented} onChange={(event) => updateDraft('endDayOffset', event.target.value as OrderTermsDraft['endDayOffset'])}>
              <option value="0">同日</option>
              <option value="1">隔日</option>
            </select>
          </label>
          <div style={{ gridColumn: 'span 2' }}>
            <p id="terms-hours-help" className="order-v2-drawer-note">
              {segmented ? '起訖時間沿用同一開始時間；結束時間按方案 A 每日服務時數推算，實際班別依各服務方案。'
                : <>時數可直接輸入，每 0.5 小時一格。{!historicalTermsCorrection && '起訖時間用於排班，'}常用班次會一併填入時間與時數。</>}
              {!segmented && suggestedHours !== null && ` 目前時段建議 ${suggestedHours} 小時。`}
            </p>
            {!segmented && suggestedHours !== null && suggestedHours !== Number(draft.serviceHoursPerDay) &&
              <button type="button" disabled={quantityLocked} onClick={() => updateDraft('serviceHoursPerDay', String(suggestedHours))}>採用建議時數</button>}
          </div>
          <label>樓層加給（NTD）
            <input aria-label="樓層加給" type="number" min="0" value={draft.floorFeeNtd} disabled={floorCorrection ? savingLocked : locked || startedServiceUnlocked} onChange={(event) => updateDraft('floorFeeNtd', event.target.value)} />
          </label>
          <label className="order-terms-change-reason">變更原因（選填）
            <textarea aria-label="條款變更原因" rows={2} maxLength={500} value={reason} disabled={floorCorrection?savingLocked:locked} onChange={(event) => setReason(event.target.value)} />
          </label>
        </div>
      </div>

      {startedServiceUnlocked && !adjustedSourceMode && !dayCountChanged && !replanDates &&
        <button type="button" disabled={quantityLocked} onClick={() => { setReplanDates(true); setPreview(null); }}>重新排班</button>}
      {(needsReplacement || unstartedDateChange) && <fieldset disabled={replacementLocked}>
        <legend>重新排班</legend>
        {startedServiceUnlocked && replanDates && !dayCountChanged &&
          <button type="button" onClick={() => { setReplanDates(false); setReplacementDates(null); setDateAllocation({}); setPreview(null); }}>沿用目前日期</button>}
        {!startedServiceUnlocked && <>
          <p className="order-terms-mode-summary">
            {automaticDates ? `${serviceMode === currentQuery.service_mode ? '沿用' : '依'}「${serviceMode}」：${automaticDates[0]} ～ ${automaticDates.at(-1)}，共 ${automaticDates.length} 天`
              : automaticLoading ? '正在試算新服務日期…'
              : !serviceMode ? '選擇排休方式' : '依選定排休方式試算服務日期。'}
          </p>
          <div className="order-terms-mode-options" role="group" aria-label="替代日期排休方式">
            {REPLACEMENT_SERVICE_MODES.map(mode => <button type="button" key={mode}
              className="btn-secondary-action order-shift-preset" aria-pressed={serviceMode === mode}
              onClick={() => { if (mode !== serviceMode) { setServiceMode(mode); setCalculatedSchedule(null); setPreview(null); setError(null); } }}
            >{mode}</button>)}
          </div>
          {automaticError && <button type="button" className="finance-btn-secondary"
            onClick={() => setScheduleRetry(value => value + 1)}>重新試算服務日期</button>}
        </>}
        {startedServiceUnlocked && actualStart && replacementDates ? <>
          <dl className="order-terms-schedule-summary">
            <div><dt>服務開始</dt><dd>{replacementDates[0]}</dd></div>
            <div><dt>最後服務日</dt><dd>{replacementDates.at(-1)}</dd></div>
            {adjustedSourceMode
              ? <><div><dt>約定服務天數</dt><dd>{targetDays} 天</dd></div><div><dt>實際班次日數</dt><dd>{replacementDates.length} 天</dd></div></>
              : <div><dt>服務天數</dt><dd>{replacementDates.length}／{targetDays} 天</dd></div>}
          </dl>
          <p>{adjustedSourceMode ? '依原約定服務日順序保留完整班次（包含拆分日期），原指派不變。修改總服務天數即可更新，不需逐日選擇。'
            : `在月曆選滿 ${targetDays} 個服務日。原開工日 ${actualStart} 已保留。`}</p>
          <div className="caregiver-schedule-block">
          <OrderServiceDateCalendar month={scheduleMonth || actualStart.slice(0, 7)}
            onMonthChange={setScheduleMonth}
            monthRange={[actualStart.slice(0, 7), lastSelectableDate.slice(0, 7)]}
            selectedDates={replacementDates}
            showHolidays={false}
            isDateDisabled={date => adjustedSourceMode || date <= actualStart || date > lastSelectableDate
              || (replacementDates.length >= targetDays && !replacementDates.includes(date))}
            onToggle={date => {
              setReplacementDates(replacementDates.includes(date)
                ? replacementDates.filter(selected => selected !== date)
                : [...replacementDates, date].sort());
              setPreview(null);
              setError(null);
            }}
          />
          </div>
          {!adjustedSourceMode && assignments.length > 1 && <OrderCaregiverScheduleCalendars
            blocks={assignments.map(assignment => ({ key: assignment.assignment_id, staffId: assignment.staff_id }))}
            dates={replacementDates}
            allocation={effectiveAllocation}
            onSelect={(date, id) => {
              setDateAllocation(current => ({ ...current, [date]: id }));
              setPreview(null);
            }}
          />}
        </> : !startedServiceUnlocked && <>
        {assignments.length === 1 && <p>指派月嫂 {staffIdentity.label(assignments[0].staff_id)}：{assignments[0].service_days} 天 → {targetDays} 天</p>}
        {assignments.length > 1 && <>
          {assignments.map(assignment => <label key={assignment.assignment_id}>{staffIdentity.label(assignment.staff_id)}（原 {assignment.service_days} 天）的新服務天數
            <input aria-label={`指派 ${assignment.assignment_id} 新服務天數`} type="number" min="1" value={allocations[assignment.assignment_id] ?? String(assignment.service_days)} onChange={(event) => { setAllocations(current => ({ ...current, [assignment.assignment_id]: event.target.value })); setPreview(null); }} />
          </label>)}
          <p role="status">已分配 {allocatedDays} / {targetDays} 天</p>
          <p>依原指派順序分配上述服務日期，合計須等於新合約天數。日期與條款將同時保存。</p>
        </>}
        </>}
      </fieldset>}

      <div className="order-v2-drawer-actions" style={{ marginTop: '12px' }}>
        <button type="button" disabled={disabledReason !== null} aria-describedby={disabledReason && status === 'idle' && !automaticLoading ? 'terms-save-disabled-reason' : undefined} onClick={() => void previewTerms()}>
          {status === 'previewing' ? '正在檢查服務條件…' : floorCorrection ? '儲存樓層費更正' : startedServiceUnlocked ? '預覽服務條件與排班' : orderedPlansDirty ? '預覽服務與計價' : '儲存服務條件'}
        </button>
        {disabledReason && status === 'idle' && !automaticLoading && <small id="terms-save-disabled-reason" role="status">{disabledReason}</small>}
      </div>

      {preview && (
        <div style={{ marginTop: '12px' }}>
          <strong>服務條件變更前後</strong>
          <p>服務天數：{preview.before.service_days} 天 → {preview.after.service_days} 天</p>
          {preview.after.ordered_pricing_choices?.length ? <>
            <p>全案合計：{orderedPlanSummary(preview.after.ordered_pricing_choices).serviceDays} 天／{orderedPlanSummary(preview.after.ordered_pricing_choices).serviceHours} 小時</p>
            <OrderedPlanPreviewTotals preview={preview} />
          </> : null}
          {!segmented && preview.before.service_hours_per_day !== preview.after.service_hours_per_day && (
            <p>每日時數：{preview.before.service_hours_per_day} 小時 → {preview.after.service_hours_per_day} 小時</p>
          )}
          <p>時段：{preview.before.service_time.start_time}～{preview.before.service_time.end_time} → {preview.after.service_time.start_time}～{preview.after.service_time.end_time}</p>
          {preview.accounting_freeze_reminder && <p role="status">{preview.accounting_freeze_reminder}</p>}
          {preview.client_finance_impact?.full_subsidy_cash_settlement && <>
            <FullSubsidyCashSettlementPreview settlement={preview.client_finance_impact.full_subsidy_cash_settlement} />
            <p>一般退款在服務完工後入帳。</p>
          </>}
          {startedServiceUnlocked && <div>
            <p>全案約定時數：{(preview.before.ordered_pricing_choices?.length ? orderedPlanSummary(preview.before.ordered_pricing_choices).serviceHours : preview.before.service_days * preview.before.service_hours_per_day)} → {(preview.after.ordered_pricing_choices?.length ? orderedPlanSummary(preview.after.ordered_pricing_choices).serviceHours : preview.after.service_days * preview.after.service_hours_per_day)} 小時</p>
            <p>確認後，新條件將套用到已服務及後續日期的有效資料。請核對既有排班、統計及帳務影響。</p>
            {!preview.accounting_freeze_reminder && preview.after.service_days < preview.before.service_days && <p>若縮短服務後有已入帳款項須退還，儲存後可在案件帳務查看待退款。</p>}
            {!outcomeUnknown && <button type="button" disabled={savingLocked || !startedChangeReady} onClick={() => void applyTerms()}>確認並儲存</button>}
          </div>}
          {!startedServiceUnlocked && orderedPlansDirty && !outcomeUnknown && <div className="order-terms-segment-actions">
            <button type="button" className="btn-secondary-action order-shift-preset" disabled={savingLocked} onClick={() => setPreview(null)}>返回修改</button>
            <button type="button" disabled={savingLocked} onClick={() => void applyTerms()}>確認並儲存</button>
          </div>}

        </div>
      )}

      {outcomeUnknown && <button type="button" disabled={status !== 'idle'} onClick={() => void applyTerms()}>重播同一筆條款提交</button>}
      {receipt && readback && !ordinaryApplied && (
        <p role="status">服務條件已儲存並重新讀取確認；合約服務 {readback.terms.service_days} 日。</p>
      )}
      {ordinaryApplied && readback && (
        <p role="status">服務條件已儲存並重新讀取確認；合約服務 {readback.terms.service_days} 日。</p>
      )}
      {receipt?.accounting_freeze_reminder && <p role="status">{receipt.accounting_freeze_reminder}</p>}
      {historicalTermsCorrection && <HistoricalAccountingPending pending={currentQuery.historical_accounting_pending ?? []} />}
      {receipt && !readback && (
        <div><p role="status">服務條件已送出，尚未確認儲存結果。</p>
          <button type="button" disabled={status !== 'idle'} onClick={() => void observeReceipt(receipt)}>重新讀取已提交條款</button></div>
      )}
      {error && <p className="order-v2-drawer-error" role="alert">{error}</p>}
    </section>
  );
};

export default OrderTermsMutationPanel;
