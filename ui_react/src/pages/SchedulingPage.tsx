/**
 * File: SchedulingPage.tsx
 * Description: 顯示排班甘特月曆、案件檔期排查與國定假日政策。
 */
import { ServiceStartSubstituteWorkbench } from '../components/ServiceStartSubstituteWorkbench';
import { serviceStartClient, type ServiceStartView } from '../api/scheduling/service_start_client';
import { sessionClient } from '../api/auth/session_client';
import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useUnsavedDraft, useUnsavedNavigation } from '../components/UnsavedChanges';
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { subscribeStaffAvailabilityChanges } from '../api/staff_availability/staff_availability_changes';
import './SchedulingPage.css';
import { loadAllStaffDirectoryPages, staffDirectoryClient } from '../api/staff_directory/staff_directory_client';
import { loadAllOrderSummaries, ordersQueryClient } from '../api/orders/order_query_client';
import { loadAllCoreStageTimelines } from '../api/orders/load_all_core_stage_timelines';
import { adaptStaffDirectoryPage, compareStaffUnionNumbers, staffDisplayLabel } from '../adapters/staff/staff_directory_adapter';
import type { StaffDirectoryCardViewModel } from '../adapters/staff/staff_directory_adapter';
import { schedulingCurrentClient } from '../api/scheduling/scheduling_current_client';
import type { SchedulingCurrentAssignment, SchedulingCurrentProjection } from '../api/scheduling/scheduling_current_schemas';
import { holidayClient } from '../api/scheduling/holiday_client';
import type { HolidayCaseRepricing } from '../api/scheduling/holiday_schemas';
import { HolidayRepricingResults } from '../components/HolidayRepricingResults';
import { staffMonthlyScheduleClient, type StaffMonthlySchedule } from '../api/scheduling/staff_monthly_schedule_client';
import { coordinatedServiceTime } from '../components/OrderServiceDateCalendar';
import { calendarServicePeriod } from '../../../line/static/service-date-calendar.js';
import { SchedulingCurrentError } from '../api/scheduling/scheduling_current_errors';
import { schedulingEligibilityCollisionClient } from '../api/scheduling/eligibility_collision_client';
import {
  staffAssignmentOptionsClient,
  type StaffAssignmentOption,
} from '../api/scheduling/staff_assignment_options_client';
import { SchedulingEligibilityCollisionError } from '../api/scheduling/eligibility_collision_errors';
import { ApiHttpError } from '../api/shared/typed_errors';
import {
  adaptSchedulingProjection,
  matchesSchedulingFilter,
  type SchedulingCalendarRowViewModel,
} from '../adapters/scheduling/scheduling_current_adapter';
import { adaptHistoricalAssignmentOverlays, mergeStaffCalendarDays, type HistoricalAssignmentOverlay } from '../adapters/scheduling/historical_assignment_overlay_adapter';
import {
  adaptSchedulingEligibilityCollision,
  type SchedulingEligibilityCollisionViewModel,
} from '../adapters/scheduling/eligibility_collision_adapter';
import {
  applyHolidayFlow,
  holidayFlowStore,
  previewHolidayFlow,
  queryHolidayFlow,
  resolveHolidayMachineState,
  retryHolidayApplyFlow,
  retryHolidayObservationFlow,
  setHolidayDraft,
  type HolidayAction,
  type HolidayApplyRequest,
  type HolidayPreviewRequest,
  type HolidayRow,
} from '../adapters/scheduling/holiday_flow_adapter';
import { candidateContactPoolClient } from '../api/scheduling/candidate_contact_pool_client';
import { Drawer } from '../components/Drawer';
import { OfficialHolidayCsvImport } from '../components/scheduling/OfficialHolidayCsvImport';
import { ServiceHandoverPage } from './ServiceHandoverPage';
import { ADMIN_VIEW_FRESH_MS, isFresh, isViewAccessDenied, keepRecent, useAdminOperationsViews, useOperationsQuery, useOperationsScroll, viewTimestamp } from './admin_operations_view_cache';

type SchedulingTab = 'calendar' | 'holidays';
type StatusFilter = 'all' | 'active' | 'waiting' | 'leave';

interface MonthSelection {
  year: number;
  month: number;
}

export interface SchedulingViewSelection {
  tab: SchedulingTab;
  month: MonthSelection;
  staffId: number | null;
  status: StatusFilter;
  search: string;
  caseNo: string;
  scrollLeft: number;
}

const STAFF_PAGE_SIZE = 20;
const CALENDAR_MONTH_CACHE_LIMIT = 600;
const EMPTY_HOLIDAYS: readonly HolidayRow[] = [];

function decodeHashComponent(value: string): string {
  return decodeURIComponent(value.replace(/\+/g, ' '));
}

function containsControlCharacter(value: string): boolean {
  return [...value].some((character) => {
    const codePoint = character.codePointAt(0) ?? 0;
    return codePoint <= 0x1f || (codePoint >= 0x7f && codePoint <= 0x9f);
  });
}

function canonicalCaseNoFromQuery(queryText: string): string {
  let decodedCaseNo: string | null = null;
  for (const pair of queryText.split('&')) {
    const separator = pair.indexOf('=');
    const encodedKey = separator === -1 ? pair : pair.slice(0, separator);
    let key: string;
    try {
      key = decodeHashComponent(encodedKey);
    } catch {
      continue;
    }
    if (key !== 'case_no') continue;
    if (decodedCaseNo !== null) return '';
    const encodedValue = separator === -1 ? '' : pair.slice(separator + 1);
    try {
      decodedCaseNo = decodeHashComponent(encodedValue);
    } catch {
      return '';
    }
  }

  const canonical = decodedCaseNo?.trim() ?? '';
  const characterCount = [...canonical].length;
  if (characterCount < 1 || characterCount > 50 || containsControlCharacter(canonical)) return '';
  return canonical;
}

export function taipeiCalendarDate(at: Date): { year: number; month: number; day: number } {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Taipei',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(at);
  const value = (type: Intl.DateTimeFormatPartTypes) => Number(parts.find((part) => part.type === type)?.value);
  return { year: value('year'), month: value('month'), day: value('day') };
}

function currentMonth(): MonthSelection {
  const now = taipeiCalendarDate(new Date());
  return { year: now.year, month: now.month };
}

function isoDate(year: number, month: number, day: number): string {
  return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
}

function todayIsoDate(): string {
  const now = taipeiCalendarDate(new Date());
  return isoDate(now.year, now.month, now.day);
}

function monthRange(selection: MonthSelection) {
  const finalDay = new Date(Date.UTC(selection.year, selection.month, 0)).getUTCDate();
  return {
    rangeStart: isoDate(selection.year, selection.month, 1),
    rangeEnd: isoDate(selection.year, selection.month, finalDay),
    totalDays: finalDay,
  };
}

export interface YearThirdSegment {
  key: string;
  year: number;
  month: number;
  thirdIndex: 0 | 1 | 2;
  columnIndex: number;
  label: '上旬' | '中旬' | '下旬';
  monthThirdLabel: string;
  rangeLabel: string;
  startDay: number;
  endDay: number;
  startDate: string;
  endDate: string;
  isActiveMonth: boolean;
  containsToday: boolean;
  todayDateStr: string;
  holidayNames: readonly string[];
}

const GANTT_THIRD_COL_WIDTH = 136;
const GANTT_TOTAL_THIRDS = 36;

/** 建立指定年份 12 個月 × 上／中／下旬三等份（共 36 欄）時間軸。 */
function buildYearThirdAxis(
  selection: MonthSelection,
  taipeiToday: string,
  monthHolidays: readonly HolidayRow[],
): YearThirdSegment[] {
  const segments: YearThirdSegment[] = [];
  for (let monthNum = 1; monthNum <= 12; monthNum += 1) {
    const finalDay = new Date(Date.UTC(selection.year, monthNum, 0)).getUTCDate();
    const defs: ReadonlyArray<{ label: '上旬' | '中旬' | '下旬'; startDay: number; endDay: number }> = [
      { label: '上旬', startDay: 1, endDay: 10 },
      { label: '中旬', startDay: 11, endDay: 20 },
      { label: '下旬', startDay: 21, endDay: finalDay },
    ];
    defs.forEach((def, idx) => {
      const thirdIndex = idx as 0 | 1 | 2;
      const startDate = isoDate(selection.year, monthNum, def.startDay);
      const endDate = isoDate(selection.year, monthNum, def.endDay);
      const isActiveMonth = monthNum === selection.month;
      const containsToday = isActiveMonth && taipeiToday >= startDate && taipeiToday <= endDate;
      const holidayNames = monthHolidays
        .filter((h) => h.holiday_date >= startDate && h.holiday_date <= endDate)
        .map((h) => `${Number(h.holiday_date.slice(8, 10))}日 ${h.holiday_name}`);
      segments.push({
        key: `${selection.year}-${monthNum}-${thirdIndex}`,
        year: selection.year,
        month: monthNum,
        thirdIndex,
        columnIndex: (monthNum - 1) * 3 + thirdIndex,
        label: def.label,
        monthThirdLabel: `${monthNum}月${def.label}`,
        rangeLabel: `${def.startDay}–${def.endDay}日`,
        startDay: def.startDay,
        endDay: def.endDay,
        startDate,
        endDate,
        isActiveMonth,
        containsToday,
        todayDateStr: containsToday ? taipeiToday : startDate,
        holidayNames,
      });
    });
  }
  return segments;
}

/** 將 YYYY-MM-DD 對應到該年度 36 欄座標軸的百分比位置。 */
function dateToYearAxisPercent(isoDateStr: string, year: number, isEnd: boolean): number {
  const yearStart = `${String(year).padStart(4, '0')}-01-01`;
  const yearEnd = `${String(year).padStart(4, '0')}-12-31`;
  if (isoDateStr < yearStart) return 0;
  if (isoDateStr > yearEnd) return 100;

  const monthNum = Number(isoDateStr.slice(5, 7));
  const day = Number(isoDateStr.slice(8, 10));
  const finalDay = new Date(Date.UTC(year, monthNum, 0)).getUTCDate();

  let thirdIndex = 0;
  let segStartDay = 1;
  let daysInSeg = 10;
  if (day <= 10) {
    thirdIndex = 0;
    segStartDay = 1;
    daysInSeg = 10;
  } else if (day <= 20) {
    thirdIndex = 1;
    segStartDay = 11;
    daysInSeg = 10;
  } else {
    thirdIndex = 2;
    segStartDay = 21;
    daysInSeg = Math.max(1, finalDay - 20);
  }

  const columnIndex = (monthNum - 1) * 3 + thirdIndex;
  const offsetDays = day - segStartDay + (isEnd ? 1 : 0);
  const clampedFraction = Math.max(0, Math.min(1, offsetDays / daysInSeg));
  return ((columnIndex + clampedFraction) / GANTT_TOTAL_THIRDS) * 100;
}

function moveMonth(selection: MonthSelection, offset: number): MonthSelection {
  const target = new Date(Date.UTC(selection.year, selection.month - 1 + offset, 1));
  return { year: target.getUTCFullYear(), month: target.getUTCMonth() + 1 };
}

function renderError(error: SchedulingCurrentError | Error): string {
  if (error instanceof SchedulingCurrentError) {
    const code = error.publicCode ?? error.code;
    const message = error.status === 504 ? '排班查詢的閘道等待後端回應逾時。'
      : error.status === 502 ? '排班查詢的閘道無法取得後端有效回應。' : error.message;
    return `${message}（錯誤代碼：${code}${error.status ? `，HTTP ${error.status}` : ''}）`;
  }
  return error.message;
}

async function loadStaffQueries<T, R>(items: readonly T[], signal: AbortSignal, query: (item: T) => Promise<R>): Promise<R[]> {
  const results: R[] = new Array(items.length);
  let nextIndex = 0;
  await Promise.all(Array.from({ length: Math.min(3, items.length) }, async () => {
    while (!signal.aborted && nextIndex < items.length) {
      const index = nextIndex++;
      results[index] = await query(items[index]);
    }
  }));
  return results;
}

function flowStateLabel(state: string): string {
  const labels: Record<string, string> = {
    idle: '尚未查詢',
    query_loading: '正在載入',
    query_ready: '資料已就緒',
    preview_loading: '正在檢查影響',
    preview_ready: '影響已確認',
    apply_pending: '正在套用變更',
    receipt_received: '變更已受理',
    requery_loading: '正在確認最新結果',
    observed: '已完成並確認',
    typed_error: '處理失敗',
    stale: '資料已變更',
    conflict: '資料有衝突',
    outcome_unknown: '結果待確認',
    observation_failed: '最新結果待確認',
  };
  return labels[state] ?? '狀態待確認';
}

function HolidayPolicyWorkspace({ onHolidayChanged }: { onHolidayChanged: (datePrefix: string) => void }) {
  const [year, setYear] = useState(() => taipeiCalendarDate(new Date()).year);
  const [fromDate, setFromDate] = useState(`${year}-01-01`);
  const [toDate, setToDate] = useState(`${year}-12-31`);
  const [action, setAction] = useState<HolidayAction>('upsert');
  const [holidayDate, setHolidayDate] = useState(todayIsoDate());
  const [holidayName, setHolidayName] = useState('');
  const [doublePay, setDoublePay] = useState(false);
  const [reason, setReason] = useState('');
  const submittingRef = useRef(false);
  const [holidayEditorTarget, setHolidayEditorTarget] = useState<'add' | string | null>(null);
  const [, setStoreRevision] = useState(0);
  const rowRequests = useRef(new Map<string, { request: HolidayApplyRequest; key: string; committed: boolean }>());
  const rowSubmitting = useRef(new Set<string>());
  const [rowPending, setRowPending] = useState<ReadonlySet<string>>(new Set());
  const [rowErrors, setRowErrors] = useState<Readonly<Record<string, string>>>({});
  const [observedRows, setObservedRows] = useState<Readonly<Record<string, HolidayRow>>>({});
  const [accountingResults, setAccountingResults] = useState<Readonly<Record<string, readonly HolidayCaseRepricing[]>>>({});
  const [accountingReadError, setAccountingReadError] = useState('');
  const [accountingReload, setAccountingReload] = useState(0);
  useEffect(() => {
    let active = true;
    setAccountingResults({});
    setAccountingReadError('');
    void holidayClient.accountingResults({ from_date: fromDate, to_date: toDate }).then(receipts => {
      if (active) setAccountingResults(previous => ({ ...Object.fromEntries(receipts.map(item => [item.holiday_date, item.case_results])), ...previous }));
    }).catch(() => { if (active) setAccountingReadError('帳務處理紀錄讀取失敗，請重新查詢。'); });
    return () => { active = false; };
  }, [fromDate, toDate, accountingReload]);

  useEffect(() => {
    const unsubscribe = holidayFlowStore.subscribe(() => setStoreRevision((value) => value + 1));
    void queryHolidayFlow({ from_date: `${year}-01-01`, to_date: `${year}-12-31` }).catch(() => undefined);
    return () => {
      unsubscribe();
      holidayFlowStore.clear();
    };
  }, []);

  const draft = holidayFlowStore.get();
  const machine = resolveHolidayMachineState(draft);
  const calendar = draft?.calendar ?? null;
  const changedHolidayDate = draft?.receipt?.holiday_date;
  useEffect(() => {
    if (changedHolidayDate) onHolidayChanged(changedHolidayDate.slice(0, 7));
  }, [changedHolidayDate, draft?.receipt, onHolidayChanged]);
  useEffect(() => { setObservedRows({}); }, [calendar]);
  const toggleDoublePay = async (holiday: HolidayRow): Promise<void> => {
    const date = holiday.holiday_date;
    if (rowSubmitting.current.has(date)) return;
    rowSubmitting.current.add(date);
    setRowPending(new Set(rowSubmitting.current));
    setRowErrors(previous => { const next = { ...previous }; delete next[date]; return next; });
    const horizon = { from_date: fromDate, to_date: toDate };
    try {
      let pending = rowRequests.current.get(date);
      if (!pending) {
        const fresh = await holidayClient.query(horizon);
        const current = fresh.holidays.find(item => item.holiday_date === date);
        if (!current) throw new Error('該日假日資料已變更，請重新查詢。');
        const command: HolidayPreviewRequest = { ...horizon, action: 'upsert', holiday_date: date,
          holiday_name: current.holiday_name, is_double_pay_default: !holiday.is_double_pay_default };
        const prepared = await holidayClient.preview(command);
        pending = { request: { ...command, expected_calendar_version: prepared.command.expected_calendar_version,
          preview_fingerprint: prepared.preview_fingerprint, reason: '' }, key: crypto.randomUUID(), committed: false };
        rowRequests.current.set(date, pending);
      }
      if (!pending.committed) {
        const receipt = await holidayClient.apply(pending.request, { idempotencyKey: pending.key });
        setAccountingResults(previous => ({ ...previous, [date]: receipt.case_results ?? [] }));
        pending.committed = true;
        onHolidayChanged(date.slice(0, 7));
      }
      const readback = await holidayClient.query(horizon);
      const result = readback.holidays.find(item => item.holiday_date === date);
      if (!result) throw new Error('無法讀回該日的假日設定，請重試。');
      setObservedRows(previous => ({ ...previous, [date]: result }));
      rowRequests.current.delete(date);
    } catch (error) {
      if (error instanceof Error && 'status' in error && error.status === 409) rowRequests.current.delete(date);
      setRowErrors(previous => ({ ...previous, [date]: error instanceof Error ? error.message : '儲存失敗，請重試。' }));
    } finally {
      rowSubmitting.current.delete(date);
      setRowPending(new Set(rowSubmitting.current));
    }
  };
  const calendarMatchesHorizon = calendar?.planning_horizon.from_date === fromDate
    && calendar.planning_horizon.to_date === toDate;
  const busy = ['query_loading', 'preview_loading', 'apply_pending', 'receipt_received', 'requery_loading', 'outcome_unknown', 'observation_failed']
    .includes(machine.type);

  const buildPreviewRequest = (
    overrides: Partial<HolidayPreviewRequest> = {},
  ): HolidayPreviewRequest | null => {
    const request: HolidayPreviewRequest = {
      action,
      holiday_date: holidayDate,
      holiday_name: action === 'upsert' ? holidayName.trim() || null : null,
      is_double_pay_default: doublePay,
      from_date: fromDate,
      to_date: toDate,
      ...overrides,
    };
    if (!request.holiday_date || !request.from_date || !request.to_date) return null;
    if (request.from_date > request.to_date) return null;
    if (request.holiday_date < request.from_date || request.holiday_date > request.to_date) return null;
    if (request.action === 'upsert' && !request.holiday_name) return null;
    return request;
  };

  useEffect(() => {
    if (!draft?.preview) return;
    const request = buildPreviewRequest();
    if (request) setHolidayDraft(request);
  }, [action, doublePay, fromDate, holidayDate, holidayName, toDate]);

  const query = () => {
    if (!fromDate || !toDate || fromDate > toDate || busy) return;
    void queryHolidayFlow({ from_date: fromDate, to_date: toDate }).catch(() => undefined);
  };

  const handleOpenEditEditor = (holiday: HolidayRow) => {
    setAction('upsert');
    setHolidayDate(holiday.holiday_date);
    setHolidayName(holiday.holiday_name);
    setDoublePay(holiday.is_double_pay_default);
    setReason('');
    setHolidayEditorTarget(holiday.holiday_date);
  };

  const handleOpenAddEditor = () => {
    setAction('upsert');
    setHolidayDate(todayIsoDate());
    setHolidayName('');
    setDoublePay(false);
    setReason('');
    setHolidayEditorTarget('add');
  };

  const handleCloseEditor = () => {
    setHolidayEditorTarget(null);
  };

  const apply = async (previewRequest = buildPreviewRequest()): Promise<void> => {
    if (!previewRequest || busy || submittingRef.current) return;
    submittingRef.current = true;
    try {
      await queryHolidayFlow({ from_date: previewRequest.from_date!, to_date: previewRequest.to_date! });
      setHolidayDraft(previewRequest);
      const prepared = await previewHolidayFlow(previewRequest);
      const { is_double_pay_default: _previewDoublePay, ...baseRequest } = previewRequest;
      const request: HolidayApplyRequest = {
        ...baseRequest,
        ...(prepared.command.is_double_pay_default !== null
          ? { is_double_pay_default: prepared.command.is_double_pay_default }
          : {}),
        expected_calendar_version: prepared.command.expected_calendar_version,
        preview_fingerprint: prepared.preview_fingerprint,
        reason: reason.trim(),
      };
      await applyHolidayFlow(request);
    } catch {
      // The flow store retains typed failures and the original command for safe retry.
    } finally {
      submittingRef.current = false;
    }
  };

  const error = draft?.error;
  const errorText = error ? error.message : null;
  const editorOpen = holidayEditorTarget !== null;
  const editedRowVisibleInCalendar = Boolean(
    holidayEditorTarget
    && holidayEditorTarget !== 'add'
    && calendar?.holidays.some(item => item.holiday_date === holidayEditorTarget),
  );
  useUnsavedDraft('國定假日', { '維護動作': action, '日期': holidayDate, '名稱': holidayName, '雙倍': doublePay ? '開' : '關', '原因': reason }, { enabled: editorOpen, busy, resetKey: draft?.status === 'observed' ? draft.receipt : null });

  const renderHolidayEditorPanel = () => (
    <section
      className="holiday-policy-inline-editor"
      aria-label={action === 'delete' ? '刪除國定假日政策表單' : holidayEditorTarget === 'add' ? '新增國定假日政策表單' : '編輯國定假日政策表單'}
    >
      <div className="holiday-policy-inline-editor-header">
        <h3>
          {action === 'delete'
            ? `🗑️ 刪除國定假日：${holidayName || holidayDate}`
            : holidayEditorTarget === 'add'
              ? '➕ 新增國定假日政策'
              : `🗓️ 編輯國定假日政策：${holidayName || holidayDate}`}
        </h3>
        <button
          type="button"
          className="holiday-policy-btn-secondary"
          onClick={handleCloseEditor}
          disabled={busy}
        >
          取消
        </button>
      </div>

      <div className="holiday-policy-form-grid">
        <label>
          變更類型
          <select
            aria-label="國定假日變更類型"
            value={action}
            disabled={busy}
            onChange={(event) => {
              const next = event.target.value as HolidayAction;
              setAction(next);
            }}
          >
            <option value="upsert">新增或更新</option>
            <option value="delete">刪除國定假日</option>
          </select>
        </label>

        <label>
          國定假日日期
          <input
            aria-label="國定假日日期"
            type="date"
            value={holidayDate}
            disabled={busy}
            onChange={(event) => setHolidayDate(event.target.value)}
          />
        </label>

        <label>
          國定假日名稱
          <input
            aria-label="國定假日名稱"
            value={holidayName}
            disabled={busy || action === 'delete'}
            maxLength={100}
            placeholder="例如 端午節"
            onChange={(event) => setHolidayName(event.target.value)}
          />
        </label>

        <label className="holiday-policy-reason">
          變更原因與審核註記（選填）
          <textarea
            aria-label="套用原因"
            value={reason}
            maxLength={500}
            disabled={busy}
            onChange={(event) => setReason(event.target.value)}
          />
        </label>
      </div>

      <div className="holiday-policy-editor-actions">
        <button
          type="button"
          className={action === 'delete' ? 'scheduling-danger' : 'scheduling-action'}
          data-control-id="scheduling.holiday.apply"
          disabled={!buildPreviewRequest() || busy}
          onClick={() => void apply()}
        >
          {busy ? '⏳ 處理中…' : action === 'delete' ? '刪除國定假日' : '儲存國定假日變更'}
        </button>
        <button
          type="button"
          className="holiday-policy-btn-secondary"
          onClick={handleCloseEditor}
          disabled={busy}
        >
          收起
        </button>
      </div>

      {calendar && !calendarMatchesHorizon && (
        <small className="holiday-policy-notice">顯示的政策屬於先前查詢區間；儲存時會查詢目前區間的最新政策。</small>
      )}

      {draft?.receipt && (
        <section className="holiday-policy-receipt" aria-live="polite">
          <div className="holiday-policy-receipt-header">
            <h3>{machine.type === 'observed' ? '國定假日政策已更新' : '國定假日變更已受理'}</h3>
            <button
              type="button"
              className="holiday-policy-btn-secondary"
              onClick={handleCloseEditor}
            >
              收起
            </button>
          </div>
          <p>
            {machine.type === 'observed'
              ? '已重新查詢並確認最新國定假日政策。'
              : machine.type === 'observation_failed'
                ? '尚未確認最新政策。請點選「重新查詢最新政策」。'
                : '正在查詢最新政策。'}
          </p>
        </section>
      )}

      {errorText && <p className="holiday-policy-notice error" role="alert">{errorText}</p>}
      {machine.type === 'outcome_unknown' && (
        <button type="button" onClick={() => void retryHolidayApplyFlow().catch(() => undefined)}>
          再次確認變更結果
        </button>
      )}
      {machine.type === 'observation_failed' && (
        <button type="button" onClick={() => void retryHolidayObservationFlow().catch(() => undefined)}>
          重新查詢最新政策
        </button>
      )}
    </section>
  );

  return (
    <section className="holiday-policy-workspace" data-surface-id="scheduling.holiday-policy">
      <header className="holiday-policy-header">
        <div>
          <p className="holiday-policy-kicker">編輯政策 → 儲存 → 查看結果</p>
          <h2>🗓️ 國定假日管理</h2>
          <p>排班前的初始建議預設跳過國定假日；人工已選日期與正式排班維持原安排。</p>
        </div>
        <div className="holiday-policy-header-actions">
          <button
            type="button"
            className="btn-primary-action"
            onClick={handleOpenAddEditor}
            disabled={busy}
          >
            ➕ 新增國定假日
          </button>
          <span className={`holiday-policy-state state-${machine.type}`}>{flowStateLabel(machine.type)}</span>
        </div>
      </header>

      <OfficialHolidayCsvImport disabled={busy} onImported={importYear => {
        onHolidayChanged(`${importYear}-`);
        setYear(importYear);
        setFromDate(`${importYear}-01-01`);
        setToDate(`${importYear}-12-31`);
      }} />

      <div className="holiday-policy-horizon">
        <label className="holiday-policy-year-field">
          年度
          <input
            aria-label="國定假日年度"
            type="number"
            min={1900}
            max={9999}
            value={year}
            disabled={busy}
            onChange={event => {
              const selected = Number(event.target.value);
              if (!Number.isInteger(selected) || selected < 1900 || selected > 9999) return;
              setYear(selected);
              const horizon = { from_date: `${selected}-01-01`, to_date: `${selected}-12-31` };
              setFromDate(horizon.from_date);
              setToDate(horizon.to_date);
              void queryHolidayFlow(horizon).catch(() => undefined);
            }}
          />
        </label>
        <label>
          查詢起日
          <input
            aria-label="國定假日查詢起日"
            type="date"
            value={fromDate}
            disabled={busy}
            onChange={(event) => setFromDate(event.target.value)}
          />
        </label>
        <label>
          查詢迄日
          <input
            aria-label="國定假日查詢迄日"
            type="date"
            value={toDate}
            disabled={busy}
            onChange={(event) => setToDate(event.target.value)}
          />
        </label>
        <button type="button" data-control-id="scheduling.holiday.query" disabled={busy || !fromDate || !toDate || fromDate > toDate} onClick={query}>
          {machine.type === 'query_loading' ? '⏳ 查詢中…' : '查詢國定假日政策'}
        </button>
      </div>

      {editorOpen && !editedRowVisibleInCalendar && renderHolidayEditorPanel()}
      {!editorOpen && errorText && <p className="holiday-policy-notice error" role="alert">{errorText}</p>}
      {calendar && (
        <section className="holiday-policy-calendar" aria-label="國定假日日曆">
          <div className="holiday-policy-meta">
            <span>區間：{calendar.planning_horizon.from_date} ～ {calendar.planning_horizon.to_date}</span>
          </div>
          {calendar.holidays.length === 0 ? (
            <p className="holiday-policy-notice">此期間沒有國定假日資料。</p>
          ) : (
            <ul className="holiday-policy-list">
              {calendar.holidays.map(sourceHoliday => {
                const holiday = observedRows[sourceHoliday.holiday_date] ?? sourceHoliday;
                const isEditingRow = holidayEditorTarget === holiday.holiday_date;
                const rowAccounting = accountingResults[holiday.holiday_date];
                const rowError = rowErrors[holiday.holiday_date];
                const showAccountingReadError = Boolean(accountingReadError && !rowAccounting);
                const hasDetails = Boolean(rowAccounting || showAccountingReadError || rowError);

                return (
                <li
                  key={holiday.holiday_date}
                  className={`holiday-policy-card${isEditingRow ? ' is-editing' : ''}`}
                >
                  <div className="holiday-policy-row-main">
                    <time className="holiday-policy-date">
                      📅 {holiday.holiday_date}
                    </time>
                    <strong className="holiday-policy-name">
                      {holiday.holiday_name}
                    </strong>
                    <span className={`holiday-policy-pay-badge ${holiday.is_double_pay_default ? 'is-enabled' : 'is-disabled'}`}>
                      {holiday.is_double_pay_default ? '雙倍已啟用' : '雙倍未啟用'}
                    </span>
                    <div className="holiday-policy-row-actions">
                      <button
                        type="button"
                        className={holiday.is_double_pay_default ? 'holiday-policy-btn-secondary' : 'scheduling-action'}
                        aria-label={`${holiday.holiday_date} ${holiday.is_double_pay_default ? '取消雙倍' : '啟用雙倍'}`}
                        disabled={rowPending.has(holiday.holiday_date)}
                        onClick={() => void toggleDoublePay(holiday)}
                      >
                        {holiday.is_double_pay_default ? '取消雙倍' : '啟用雙倍'}
                      </button>
                      <button
                        type="button"
                        className="holiday-policy-btn-secondary"
                        aria-expanded={isEditingRow}
                        onClick={() => (isEditingRow ? handleCloseEditor() : handleOpenEditEditor(holiday))}
                        disabled={busy}
                      >
                        {isEditingRow ? '✏️ 編輯中' : '✏️ 編輯'}
                      </button>
                    </div>
                  </div>

                  {hasDetails && (
                    <div className="holiday-policy-row-details">
                      {rowAccounting && <HolidayRepricingResults results={rowAccounting} />}
                      {showAccountingReadError && (
                        <p className="holiday-policy-row-feedback">
                          {accountingReadError}
                          <button type="button" className="holiday-policy-btn-secondary" onClick={() => setAccountingReload(value => value + 1)}>
                            重新讀取帳務紀錄
                          </button>
                        </p>
                      )}
                      {rowError && (
                        <p className="holiday-policy-row-feedback is-error" role="alert">
                          {rowError}
                          <button
                            type="button"
                            className="holiday-policy-btn-secondary"
                            disabled={rowPending.has(holiday.holiday_date)}
                            onClick={() => void toggleDoublePay(holiday)}
                          >
                            重試
                          </button>
                        </p>
                      )}
                    </div>
                  )}

                  {isEditingRow && renderHolidayEditorPanel()}
                </li>
              ); })}
            </ul>
          )}
        </section>
      )}
    </section>
  );
}

export type CalendarRowState =
  | {
      kind: 'loaded';
      row: SchedulingCalendarRowViewModel;
      assignments?: readonly SchedulingCurrentAssignment[];
    }
  | { kind: 'empty' }
  | { kind: 'terms_incomplete' }
  | { kind: 'error'; message: string };

interface CalendarCaseOption {
  caseNo: string;
  label: string;
  startDate: string;
  endDate: string;
}

type CalendarCaseOptionsState =
  | { kind: 'loading' }
  | { kind: 'ready'; options: readonly CalendarCaseOption[] }
  | { kind: 'error'; message: string };

export interface CalendarCaseOptions {
  options: readonly CalendarCaseOption[];
  summaries: Record<string, OrderSummaryInfo>;
  staffAssignments: ReadonlyMap<number, readonly StaffAssignmentOption[]>;
}


type SchedulingDiagnosticTone = 'unavailable' | 'active' | 'waiting' | 'leave';

type EligibilityCollisionState =
  | { kind: 'idle' }
  | { kind: 'loading'; caseNo: string }
  | { kind: 'ready'; data: SchedulingEligibilityCollisionViewModel }
  | { kind: 'error'; message: string };

type CaseEligibilityRowState =
  | { kind: 'loading' }
  | { kind: 'ready'; data: SchedulingEligibilityCollisionViewModel }
  | { kind: 'error'; message: string };

type FullIntervalOutcome =
  | 'available'
  | 'hard_conflict'
  | 'reservation_conflict'
  | 'requires_review'
  | 'checking'
  | 'unknown';

function eligibilityErrorMessage(error: unknown): string {
  if (!(error instanceof SchedulingEligibilityCollisionError)) {
    return '資格與檔期服務暫時無法回應，請稍後重試。';
  }
  if (error.code === 'SCHEDULING_ELIGIBILITY_NOT_FOUND') {
    return '找不到指定案件或服務人員，請確認案件編號與人員後重試。';
  }
  if (error.code === 'SCHEDULING_ELIGIBILITY_CONFLICT') {
    return '案件或排班版本已變更，請重新查詢最新資料。';
  }
  if (error.code === 'SCHEDULING_ELIGIBILITY_UNAUTHENTICATED') {
    return '目前沒有資格查詢權限，請確認管理員登入狀態。';
  }
  if (error.code === 'SCHEDULING_ELIGIBILITY_VALIDATION') {
    return '資格查詢所需資料未齊。請在「待辦看板」開啟本案，核對「確認服務日期與排班」和「編輯客戶與訂單資料」的服務時段，並在月嫂詳情核對「完整資格主檔」。';
  }
  return '資格與檔期服務暫時無法回應，請稍後重試。';
}

function eligibilityDisplay(data: SchedulingEligibilityCollisionViewModel) {
  const eligibility = {
    eligible: '資格符合',
    ineligible: '資格不符合',
    partial: '資格資料待補正',
    unavailable: '資格主檔待建立',
  }[data.eligibility];
  const outcome = fullIntervalOutcome({ kind: 'ready', data });
  const availability = {
    available: '檔期可用',
    hard_conflict: '檔期衝突阻擋',
    reservation_conflict: '檔期有警示',
    requires_review: '檔期待核對',
    checking: '檔期確認中',
    unknown: '檔期狀態未知',
  }[outcome];
  const coverage = {
    complete: '完整',
    incomplete: '不完整',
    requires_review: '需人工確認（資料待補正）',
    unavailable: '覆蓋資料待建立',
  }[data.coverage.status];
  const needsCorrection = data.partialData.length > 0
    || data.eligibility === 'partial'
    || data.eligibility === 'unavailable'
    || data.availability === 'requires_review'
    || data.availability === 'unknown'
    || data.qualificationChecks.some((check) => check.status === 'unknown')
    || data.collisions.some((collision) => collision.severity === 'requires_review')
    || data.coverage.status !== 'complete';
  return { eligibility, availability, coverage, needsCorrection, outcome };
}

function qualificationStatusLabel(status: SchedulingEligibilityCollisionViewModel['qualificationChecks'][number]['status']): string {
  if (status === 'pass') return '通過';
  if (status === 'fail') return '不通過';
  return '資料待補正（無法判定）';
}

function collisionSeverityLabel(severity: SchedulingEligibilityCollisionViewModel['collisions'][number]['severity']): string {
  return { hard_block: '排班阻擋', advisory: '檔期警示', requires_review: '資料待補正（需人工確認）' }[severity];
}

function qualificationCheckLabel(code: string): string {
  const labels: Record<string, string> = {
    active_lifecycle: '目前接案狀態',
    service_region: '服務區域',
    cooking_requirement: '下廚需求',
    preferred_service_days: '正式服務天數',
    daily_service_hours: '每日工時',
    service_qualification: '服務資格',
  };
  return labels[code] ?? '媒合條件';
}

function collisionKindLabel(kind: SchedulingEligibilityCollisionViewModel['collisions'][number]['kind']): string {
  const labels: Record<SchedulingEligibilityCollisionViewModel['collisions'][number]['kind'], string> = {
    assignment_interval: '既有指派期間',
    official_schedule: '正式班次',
    same_day_other_shift: '同日他案排班（請確認轉場通勤時間）',
    waiting_deposit_lock: '等待定金確認，檔期暫時保留',
    established_order_lock: '已成立案件檔期鎖定（尚未轉正式排班），不可重複推薦',
    seven_day_buffer: '7 天排班緩衝期',
    staff_unavailability: '不可服務期間',
    historical_reservation: '歷史預定',
    legacy_schedule: '歷史排班資料',
    data_integrity: '排班資料完整性',
  };
  return labels[kind];
}

function businessSchedulingDetail(detail: string): string {
  return detail.replace(/\blineage\b/gi, '來源關聯');
}

interface SchedulingDiagnosticBadge {
  tone: SchedulingDiagnosticTone;
  text: string;
}

const LOADING_DIAGNOSTIC: SchedulingDiagnosticBadge = {
  tone: 'unavailable',
  text: '⚪ 正在載入排班',
};

const NO_OCCUPANCY_DIAGNOSTIC: SchedulingDiagnosticBadge = {
  tone: 'unavailable',
  text: '⚪ 本月無排班占用',
};

function getStaffDiagnosticBadge(
  state: CalendarRowState | undefined,
  caseOutcome?: FullIntervalOutcome,
): SchedulingDiagnosticBadge {
  if (caseOutcome) {
    if (caseOutcome === 'hard_conflict') return { tone: 'leave', text: '🔴 整段檔期有衝突' };
    if (caseOutcome === 'reservation_conflict') return { tone: 'waiting', text: '🟡 服務日有檔期警示' };
    if (caseOutcome === 'available') return { tone: 'active', text: '🟢 完整檔期可排' };
    if (caseOutcome === 'checking') return { tone: 'unavailable', text: '⚪ 正在確認整段檔期' };
    return { tone: 'unavailable', text: '⚪ 整段檔期待核對' };
  }
  if (!state) {
    return LOADING_DIAGNOSTIC;
  }
  if (state.kind === 'empty') {
    return NO_OCCUPANCY_DIAGNOSTIC;
  }
  if (state.kind === 'terms_incomplete') {
    return { tone: 'waiting', text: '🟡 ⚠️ 時段未確認 (需補齊資料)' };
  }
  if (state.kind === 'error') {
    return { tone: 'unavailable', text: '⚪ 查詢異常／無法判定' };
  }
  const row = state.row;

  const hasLeave = row.days.some((d) => d.tone === 'leave');
  const hasBuffer = row.days.some((d) => d.tone === 'buffer');
  const hasWaiting = row.days.some((d) => d.tone === 'waiting');
  const hasActive = row.days.some((d) => d.tone === 'active');
  const hasActiveAssignment = row.assignmentStatuses.includes('active');
  const hasPlannedAssignment = row.assignmentStatuses.includes('planned');
  const hasCompletedAssignment = row.assignmentStatuses.includes('completed');
  const hasUnknownOfficialWorkday = row.assignmentStatuses.length === 0
    && row.days.some((day) => (
      day.occupancyKinds.includes('official_workday')
      && day.assignmentStatuses.length === 0
    ));

  if (hasLeave) {
    return { tone: 'leave', text: '🟣 服務中請假留停 (待代班)' };
  }
  if (hasActiveAssignment) {
    return { tone: 'active', text: '🟢 正常履約中' };
  }
  if (hasPlannedAssignment) {
    return { tone: 'active', text: '🟢 已排定待開始' };
  }
  if (hasWaiting) {
    return { tone: 'waiting', text: '🔵 等待定金確認，檔期暫時保留' };
  }
  if (hasBuffer) {
    return { tone: 'waiting', text: '🟡 7 天排班緩衝期' };
  }
  if (hasUnknownOfficialWorkday) {
    return { tone: 'waiting', text: '⚠️ 服務狀態未知／資料待補正' };
  }
  if (hasCompletedAssignment || hasActive) {
    return { tone: 'active', text: '⚪ 服務已完成' };
  }
  return NO_OCCUPANCY_DIAGNOSTIC;
}

interface CaseDemandMonth extends MonthSelection {
  startDay: number;
  endDay: number;
}

function fullIntervalOutcome(state: CaseEligibilityRowState | undefined): FullIntervalOutcome {
  if (!state || state.kind === 'loading') return 'checking';
  if (state.kind === 'error') return 'unknown';
  const { availability, collisions, coverage } = state.data;
  if (coverage.missing_dates.length || collisions.some(item => item.severity === 'hard_block')) return 'hard_conflict';
  if (availability !== 'available' || coverage.status !== 'complete') return 'requires_review';
  return collisions.some(item => item.severity === 'advisory') ? 'reservation_conflict' : 'available';
}

function visibleCaseInterval(
  option: CalendarCaseOption | undefined,
  selection: MonthSelection,
): CaseDemandMonth | null {
  if (!option) return null;
  const range = monthRange(selection);
  if (option.endDate < range.rangeStart || option.startDate > range.rangeEnd) return null;
  const visibleStart = option.startDate < range.rangeStart ? range.rangeStart : option.startDate;
  const visibleEnd = option.endDate > range.rangeEnd ? range.rangeEnd : option.endDate;
  return {
    year: selection.year,
    month: selection.month,
    startDay: Number(visibleStart.slice(8, 10)),
    endDay: Number(visibleEnd.slice(8, 10)),
  };
}

// 動態將 Server 天數投影合併為連續甘特區間條塊（支援跨月全期展示與 Ghost Projection 幽靈透視）
interface OrderSummaryInfo {
  clientName: string;
  startDate: string | null;
  endDate: string | null;
}

interface SpanEnrichmentContext {
  year: number;
  month: number;
  orderSummariesByCaseNo: Record<string, OrderSummaryInfo>;
  staffAssignments: readonly StaffAssignmentOption[];
  projectionAssignments: readonly SchedulingCurrentAssignment[];
}

interface GanttSpan {
  id: string;
  startDay: number;
  endDay: number;
  visualStartDate: string;
  visualEndDate: string;
  assignmentRange?: OrderServiceRange;
  tone: 'active' | 'rest' | 'buffer' | 'leave' | 'waiting' | 'available' | 'unavailable' | 'conflict' | 'deposit-conflict' | 'historical';
  caseProjection?: 'demand' | 'impact';
  icon?: string;
  clientName?: string;
  caseText: string;
  dateRangeText?: string;
  dailyTimeText?: string;
  statusLabel?: string;
  lane?: number;
  shift?: StaffMonthlySchedule['days'][number];
}

interface OrderServiceRange {
  start: string;
  end: string;
}

interface HistoricalCaseRanges {
  planned: OrderServiceRange | null;
  service: OrderServiceRange | null;
}

interface CalendarMonthTarget extends MonthSelection {
  staff: StaffDirectoryCardViewModel;
}

interface CalendarMonthResult {
  kind: 'settled';
  row: CalendarRowState;
  canonical?: SchedulingCurrentProjection;
  monthly?: StaffMonthlySchedule;
  overlays: readonly HistoricalAssignmentOverlay[];
  ranges: ReadonlyMap<string, HistoricalCaseRanges | null>;
  historicalError: string | null;
  canonicalDenied?: true;
  historicalDenied?: true;
}

type CalendarMonthState = { kind: 'unloaded' } | { kind: 'loading' } | CalendarMonthResult;

export interface CalendarMonthCacheEntry {
  target: CalendarMonthTarget;
  result: CalendarMonthResult;
  updatedAt: number;
  checkedAt: number;
  invalidated: boolean;
  previous?: CalendarMonthResult;
  retry?: 'all' | 'failed';
}

function calendarMonthKey(staffId: number, year: number, month: number): string {
  return `${staffId}:${year}:${month}`;
}

function calendarMonthFailed(result: CalendarMonthResult): boolean {
  return !result.canonical || result.historicalError !== null;
}

function calendarMonthDisplay(entry: CalendarMonthCacheEntry): CalendarMonthResult {
  const { result, previous } = entry;
  if (!previous) return result;
  return {
    ...result,
    ...(result.canonical || result.canonicalDenied ? {} : { row: previous.row, canonical: previous.canonical }),
    ...(result.monthly || result.historicalDenied ? {} : { monthly: previous.monthly, overlays: previous.overlays, ranges: previous.ranges }),
  };
}

function orderServiceRange(start: string | null, end: string | null): OrderServiceRange | null {
  return start && end && start <= end ? { start, end } : null;
}

async function loadHistoricalCaseRanges(caseNo: string, signal: AbortSignal): Promise<HistoricalCaseRanges | null> {
  try {
    const order = await ordersQueryClient.getOrderDetail(caseNo, { signal });
    return {
      planned: orderServiceRange(order.start_date, order.end_date),
      service: orderServiceRange(order.actual_start_date ?? order.start_date, order.actual_end_date ?? order.end_date),
    };
  } catch {
    return null;
  }
}

async function loadCalendarMonth(
  target: CalendarMonthTarget,
  signal: AbortSignal,
  previous?: CalendarMonthResult,
): Promise<CalendarMonthResult> {
  const { staff, year, month } = target;
  const { rangeStart, rangeEnd } = monthRange(target);
  const readCanonical = async (): Promise<Pick<CalendarMonthResult, 'row' | 'canonical' | 'canonicalDenied'>> => {
    if (previous?.canonical) return { row: previous.row, canonical: previous.canonical };
    try {
      const canonical = await schedulingCurrentClient.queryCurrentCalendar(
        { staffId: staff.id, rangeStart, rangeEnd }, { signal },
      );
      const row: CalendarRowState = canonical.days.length === 0
        ? { kind: 'empty' }
        : { kind: 'loaded', row: adaptSchedulingProjection(staff, canonical), assignments: canonical.assignments };
      return { row, canonical };
    } catch (caught) {
      const row: CalendarRowState = caught instanceof SchedulingCurrentError
        && caught.publicCode === 'service_time_terms_incomplete'
        ? { kind: 'terms_incomplete' }
        : { kind: 'error', message: renderError(caught instanceof Error ? caught : new Error('排班日曆查詢失敗')) };
      return { row, canonicalDenied: isViewAccessDenied(caught) ? true : undefined };
    }
  };

  const readHistorical = async (): Promise<Pick<CalendarMonthResult, 'monthly' | 'overlays' | 'ranges' | 'historicalError' | 'historicalDenied'>> => {
    if (previous && previous.historicalError === null) {
      const { monthly, overlays, ranges } = previous;
      return { monthly, overlays, ranges, historicalError: null };
    }
    const ranges = new Map<string, HistoricalCaseRanges | null>();
    try {
      const monthly = await staffMonthlyScheduleClient.query(staff.id, year, month, { signal });
      const overlays = adaptHistoricalAssignmentOverlays(monthly);
      const legacyCases = new Set<string>();
      for (const day of monthly.days) {
        if ((day.status !== 'historical_assignment' && day.status !== 'historical_reservation') || !day.case_no) continue;
        const { order_start_date: start, order_end_date: end,
          order_actual_start_date: actualStart, order_actual_end_date: actualEnd } = day;
        if (start === undefined || end === undefined || actualStart === undefined || actualEnd === undefined) {
          legacyCases.add(day.case_no);
          continue;
        }
        ranges.set(day.case_no, {
          planned: orderServiceRange(start, end),
          service: orderServiceRange(actualStart ?? start, actualEnd ?? end),
        });
      }
      for (const caseNo of legacyCases) {
        if (signal.aborted) break;
        if (!ranges.has(caseNo)) ranges.set(caseNo, await loadHistoricalCaseRanges(caseNo, signal));
      }
      return { monthly, overlays, ranges, historicalError: null };
    } catch (caught) {
      return {
        overlays: [], ranges,
        historicalDenied: isViewAccessDenied(caught) ? true : undefined,
        historicalError: caught instanceof Error ? caught.message : '歷史指派月曆載入失敗。',
      };
    }
  };

  const [canonical, historical] = await Promise.all([readCanonical(), readHistorical()]);
  return { kind: 'settled', ...canonical, ...historical };
}

function resolveOrderSpanEnrichment(
  caseNo: string | null | undefined,
  assignmentId: number | null | undefined,
  spanStartDate: string,
  spanEndDate: string,
  context?: SpanEnrichmentContext,
): {
  clientName?: string;
  fullStartDate: string;
  fullEndDate: string;
  dateRangeText: string;
  dailyTimeText?: string;
} {
  if (!context || (!caseNo && assignmentId == null)) {
    return {
      fullStartDate: spanStartDate,
      fullEndDate: spanEndDate,
      dateRangeText: spanStartDate === spanEndDate ? spanStartDate : `${spanStartDate} ～ ${spanEndDate}`,
    };
  }
  const optAssign = context.staffAssignments.find(
    (item) => assignmentId == null ? item.case_no === caseNo : item.id === assignmentId && (!caseNo || item.case_no === caseNo),
  );
  const projAssign = context.projectionAssignments.find(
    (item) => assignmentId == null ? item.case_no === caseNo : item.assignment_id === assignmentId && (!caseNo || item.case_no === caseNo),
  );
  const summary = caseNo ? context.orderSummariesByCaseNo[caseNo] : undefined;
  const assignmentRange = orderServiceRange(projAssign?.assigned_start_date ?? null, projAssign?.assigned_end_date ?? null)
    ?? orderServiceRange(optAssign?.assigned_start_date ?? null, optAssign?.assigned_end_date ?? null);

  const fullStartDate = assignmentId == null
    ? optAssign?.actual_start_date ?? optAssign?.assigned_start_date ?? summary?.startDate ?? projAssign?.assigned_start_date ?? spanStartDate
    : assignmentRange?.start ?? spanStartDate;
  const fullEndDate = assignmentId == null
    ? optAssign?.actual_end_date ?? optAssign?.assigned_end_date ?? summary?.endDate ?? projAssign?.assigned_end_date ?? spanEndDate
    : assignmentRange?.end ?? spanEndDate;
  const dateRangeText = fullStartDate === fullEndDate
    ? fullStartDate
    : `${fullStartDate} ～ ${fullEndDate}`;

  const firstTime = projAssign?.first_service_at?.slice(11, 16);
  const endTime = projAssign?.completion_at?.slice(11, 16);
  const dailyTimeText = firstTime && endTime
    ? (projAssign?.actual_hours === 24 && firstTime === endTime
      ? `${firstTime}–翌日${endTime} (24H)`
      : `${firstTime}–${endTime}`)
    : undefined;

  return {
    clientName: summary?.clientName,
    fullStartDate,
    fullEndDate,
    dateRangeText,
    dailyTimeText,
  };
}

function assignNonOverlappingLanes(spans: GanttSpan[]): GanttSpan[] {
  const occupiedByLane: Array<Array<{ start: string; end: string }>> = [];
  return spans.map((span) => {
    if (span.lane !== undefined) {
      while (occupiedByLane.length <= span.lane) occupiedByLane.push([]);
      occupiedByLane[span.lane].push({ start: span.visualStartDate, end: span.visualEndDate });
      return span;
    }
    let assignedLane = 0;
    while (assignedLane < occupiedByLane.length) {
      const hasOverlap = occupiedByLane[assignedLane].some(
        (slot) => span.visualStartDate <= slot.end && span.visualEndDate >= slot.start,
      );
      if (!hasOverlap) break;
      assignedLane += 1;
    }
    if (!occupiedByLane[assignedLane]) occupiedByLane[assignedLane] = [];
    occupiedByLane[assignedLane].push({ start: span.visualStartDate, end: span.visualEndDate });
    return { ...span, lane: assignedLane };
  });
}

function showHistoricalCaseRanges(spans: GanttSpan[], ranges?: ReadonlyMap<string, HistoricalCaseRanges | null>): GanttSpan[] {
  const positioned: GanttSpan[] = [];
  const completeCases = new Map<string, GanttSpan>();
  for (const span of spans) {
    if (span.tone !== 'historical') {
      positioned.push(span);
      continue;
    }
    const reservation = span.shift?.status === 'historical_reservation';
    const caseRanges = ranges?.get(span.caseText);
    const range = reservation ? caseRanges?.planned : caseRanges?.service;
    if (!range) {
      positioned.push({ ...span, dateRangeText: '整案日期不可用' });
      continue;
    }
    const key = `${reservation ? 'reservation' : 'assignment'}:${span.caseText}`;
    const previous = completeCases.get(key);
    if (previous) {
      if (previous.dailyTimeText !== span.dailyTimeText) previous.dailyTimeText = undefined;
      continue;
    }
    const text = range.start === range.end ? range.start : `${range.start} ～ ${range.end}`;
    completeCases.set(key, {
      ...span,
      visualStartDate: range.start,
      visualEndDate: range.end,
      dateRangeText: text,
      lane: undefined,
    });
  }
  return assignNonOverlappingLanes([...positioned, ...completeCases.values()]);
}

function monthlyShiftSpans(
  schedule: ReturnType<typeof mergeStaffCalendarDays>,
  context?: SpanEnrichmentContext,
): GanttSpan[] {
  const sortedDays = [...schedule.days].sort((a, b) => a.work_date.localeCompare(b.work_date));
  const spans: GanttSpan[] = [];
  const activeOrderSpans = new Map<string, GanttSpan>();
  const previous = new Map<string, GanttSpan>();
  const lanes = new Map<number, number>();
  const tones = {
    working: 'active',
    resting: 'active',
    historical_assignment: 'historical',
    historical_reservation: 'historical',
    waiting_deposit_lock: 'waiting',
    staff_unavailability: 'leave',
    buffer: 'buffer',
  } as const;
  const labels = {
    working: '排班',
    resting: '排班',
    historical_assignment: '歷史指派',
    historical_reservation: '歷史預定',
    waiting_deposit_lock: '等待訂金',
    staff_unavailability: '不可服務',
    buffer: '緩衝提醒',
  } as const;

  for (const shift of sortedDays) {
    if (shift.status === 'available') continue;
    const day = Number(shift.work_date.slice(8));
    const isHistorical = tones[shift.status] === 'historical';
    const continuation = !!shift.service_date && shift.service_date !== shift.work_date;
    const orderKey = shift.case_no || shift.assignment_id
      ? `${shift.case_no ?? ''}#${shift.assignment_id ?? ''}`
      : null;
    const statusLabel = shift.status === 'historical_assignment' && !shift.starts_at
      ? '歷史指派區間（不計入工時）'
      : (shift.status === 'working' || shift.status === 'resting') && shift.assignment_status === 'completed'
        ? '服務已結束'
        : labels[shift.status];

    // 合併正式跨日續班與同案排休日，歷史續班另列。
    if (orderKey && !isHistorical && (continuation || shift.status === 'resting')) {
      const existing = activeOrderSpans.get(orderKey);
      if (existing && existing.endDay >= day - 1 && existing.statusLabel === statusLabel) {
        existing.endDay = Math.max(existing.endDay, day);
        if (continuation && !existing.dailyTimeText?.includes('續班')) {
          existing.dailyTimeText = `${existing.dailyTimeText ?? ''} 續班`.trim();
        }
        if (shift.work_date > existing.visualEndDate) {
          existing.visualEndDate = shift.work_date;
        }
        continue;
      }
    }

    const lane = lanes.get(day) ?? 0;
    lanes.set(day, lane + 1);

    const time = shift.service_hours_override
      ? `${shift.service_hours_override} 小時・${coordinatedServiceTime}`
      : shift.starts_at && shift.ends_at
      ? `${continuation ? '00:00' : shift.starts_at.slice(11, 16)}–${shift.ends_at.slice(0, 10) > shift.work_date ? '翌日' : ''}${shift.ends_at.slice(11, 16)}${continuation ? ' 續班' : ''}`
      : shift.status === 'working' || shift.status === 'historical_assignment'
        ? '未設定每日時段'
        : shift.status === 'waiting_deposit_lock' ? '時段未確認' : '';

    const key = [shift.case_no, shift.assignment_id, shift.lock_id, shift.unavailability_block_id, shift.status, statusLabel, lane, time].join(':');
    const prior = previous.get(key);
    if (prior?.endDay === day - 1) {
      prior.endDay = day;
      if (shift.work_date > prior.visualEndDate) {
        prior.visualEndDate = shift.work_date;
      }
      continue;
    }

    const icon = shift.status === 'working' || shift.status === 'resting'
      ? '🟢'
      : shift.status === 'waiting_deposit_lock'
        ? '🔵'
        : shift.status === 'staff_unavailability'
          ? '🟣'
          : shift.status === 'buffer'
            ? '🔒'
            : '🕘';

    const span: GanttSpan = {
      id: `${key}:${day}`,
      startDay: day,
      endDay: day,
      visualStartDate: shift.work_date,
      visualEndDate: shift.work_date,
      lane,
      icon,
      tone: tones[shift.status],
      clientName: shift.client_name ?? undefined,
      caseText: shift.case_no || labels[shift.status],
      dailyTimeText: time || undefined,
      statusLabel,
      shift,
    };
    spans.push(span);
    previous.set(key, span);
    if (orderKey && (shift.status === 'working' || shift.status === 'resting')) {
      activeOrderSpans.set(orderKey, span);
    }
  }
  return spans.map((span) => {
    const shift = span.shift;
    const isFormalAssignment = shift?.assignment_id != null && (shift.status === 'working' || shift.status === 'resting');
    const enrichment = resolveOrderSpanEnrichment(
      shift?.case_no,
      shift?.assignment_id,
      span.visualStartDate,
      isFormalAssignment ? span.visualEndDate : span.visualStartDate,
      context,
    );
    return {
      ...span,
      assignmentRange: isFormalAssignment
        ? { start: enrichment.fullStartDate, end: enrichment.fullEndDate }
        : undefined,
      clientName: enrichment.clientName ?? span.clientName,
      dateRangeText: enrichment.dateRangeText,
      dailyTimeText: span.dailyTimeText ?? enrichment.dailyTimeText,
    };
  });
}

function caseShiftSpans(
  option: CalendarCaseOption,
  intervals: readonly CaseDemandMonth[],
  state: CaseEligibilityRowState | undefined,
  lane: number,
): GanttSpan[] {
  const data = state?.kind === 'ready' ? state.data : undefined;
  const collisionsByDate = new Map<string, SchedulingEligibilityCollisionViewModel['collisions']>();
  for (const collision of data?.collisions ?? []) {
    if (!collision.collision_date) continue;
    const collisions = collisionsByDate.get(collision.collision_date) ?? [];
    collisions.push(collision);
    collisionsByDate.set(collision.collision_date, collisions);
  }
  const missingDates = new Set(data?.coverage.missing_dates);
  const reviewDates = new Set(data?.coverage.review_dates);
  const dateRangeText = `${option.startDate} ～ ${option.endDate}`;
  const result: GanttSpan[] = [];
  for (const { year, month, startDay, endDay } of intervals) {
    const dateForDay = (day: number) => `${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
    result.push({
      id: `case-demand-${dateForDay(startDay)}`,
      startDay, endDay, lane,
      visualStartDate: dateForDay(startDay),
      visualEndDate: dateForDay(endDay),
      tone: 'unavailable',
      caseProjection: 'demand',
      caseText: `${option.caseNo} · 服務需求`,
      dateRangeText,
    });
    for (let day = startDay; day <= endDay; day += 1) {
      const date = dateForDay(day);
      const evidence = collisionsByDate.get(date) ?? [];
      const hard = missingDates.has(date) || evidence.some(item => item.severity === 'hard_block');
      const review = reviewDates.has(date) || evidence.some(item => item.severity === 'requires_review');
      const advisory = evidence.some(item => item.severity === 'advisory');
      if (!hard && !review && !advisory) continue;
      const impact: { tone: GanttSpan['tone']; label: string; fallback: string } = hard
        ? { tone: 'conflict', label: '時段衝突', fallback: '服務日未覆蓋' }
        : review
          ? { tone: 'unavailable', label: '檔期待核對', fallback: '服務資料待核對' }
          : { tone: 'deposit-conflict', label: '檔期警示', fallback: '服務日有檔期警示' };
      const reasons = [...new Set(evidence.map(item => collisionKindLabel(item.kind)))];
      result.push({
        id: `case-impact-${date}`,
        startDay: day,
        endDay: day,
        lane: lane + 1,
        visualStartDate: date,
        visualEndDate: date,
        tone: impact.tone,
        caseProjection: 'impact',
        caseText: `${option.caseNo} · ${impact.label}`,
        dateRangeText,
        statusLabel: `${date} ${reasons.length ? reasons.join('、') : impact.fallback}`,
      });
    }
  }
  return result;
}

const SchedulingWorkbench: React.FC = () => {
  const { requestLeave } = useUnsavedNavigation();
  const views = useAdminOperationsViews();
  const cache = views.scheduling;
  const [selection] = useState(() => cache.selection);
  const invalidateHolidays = useCallback((datePrefix: string) => {
    cache.holidays.invalidate(key => key.startsWith(datePrefix));
  }, [cache]);
  const directory = cache.directory.read('active');
  const [activeTab, setActiveTab] = useState<SchedulingTab>(selection?.tab ?? 'calendar');
  const [staffList, setStaffList] = useState<StaffDirectoryCardViewModel[]>(() => directory?.data.staff ?? []);
  const [directoryLoading, setDirectoryLoading] = useState(() => !isFresh(directory));
  const [directoryError, setDirectoryError] = useState<string | null>(null);
  const [directoryNextCursor, setDirectoryNextCursor] = useState<number | null>(() => directory?.data.nextCursor ?? null);
  const [directoryLoadingMore, setDirectoryLoadingMore] = useState(false);
  const [directoryNextPageError, setDirectoryNextPageError] = useState<string | null>(null);

  const [selectedStaffId, setSelectedStaffId] = useState<number | null>(selection?.staffId ?? null);
  const [month, setMonth] = useState<MonthSelection>(() => selection?.month ?? currentMonth());
  const [holidayReload, setHolidayReload] = useState(0);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>(selection?.status ?? 'all');
  const [searchKeyword, setSearchKeyword] = useState(selection?.search ?? '');

  const [calendarCache, setCalendarCache] = useState<ReadonlyMap<string, CalendarMonthCacheEntry>>(() => new Map(cache.months));
  const [availabilityRevision, setAvailabilityRevision] = useState(0);
  const [eligibilityCaseNo, setEligibilityCaseNo] = useState('');
  const [eligibilityState, setEligibilityState] = useState<EligibilityCollisionState>({ kind: 'idle' });
  const [collisionDrawerOpen, setCollisionDrawerOpen] = useState(false);

  // 🔮 洽談案件幽靈投影 (Ghost Projection) 狀態：預設沒有選擇案件
  const [selectedCaseNo, setSelectedCaseNo] = useState(selection?.caseNo ?? '');
  const [caseEligibilityRows, setCaseEligibilityRows] = useState<Record<number, CaseEligibilityRowState>>({});
  const [caseOptionsRetryGeneration, setCaseOptionsRetryGeneration] = useState(0);
  const [candidatePoolAdding, setCandidatePoolAdding] = useState<boolean>(false);
  const [candidatePoolSuccess, setCandidatePoolSuccess] = useState<{ caseNo: string; message: string } | null>(null);
  const [candidatePoolError, setCandidatePoolError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const directoryControllerRef = useRef<AbortController | null>(null);
  const directoryPendingCursorRef = useRef<number | null>(null);
  const directorySentinelRef = useRef<HTMLDivElement | null>(null);
  const calendarHeaderScrollRef = useRef<HTMLDivElement | null>(null);
  const calendarBodyScrollRef = useRef<HTMLDivElement | null>(null);
  const pendingTodayScrollRef = useRef<MonthSelection | null>(null);
  const positionedCalendarRef = useRef<{ body: HTMLDivElement; month: MonthSelection } | null>(null);
  const restoreHorizontalScroll = useRef(selection?.scrollLeft);
  const [scrollLeftValue, setScrollLeftValue] = useState(selection?.scrollLeft ?? 0);
  useOperationsScroll(views, 'scheduling', true);
  useLayoutEffect(() => {
    cache.selection = { tab: activeTab, month, staffId: selectedStaffId, status: statusFilter,
      search: searchKeyword, caseNo: selectedCaseNo, scrollLeft: scrollLeftValue };
  }, [cache, activeTab, month, selectedStaffId, statusFilter, searchKeyword, selectedCaseNo, scrollLeftValue]);
  const [scrollMetrics, setScrollMetrics] = useState({
    max: GANTT_TOTAL_THIRDS * GANTT_THIRD_COL_WIDTH,
    thumbWidth: 160,
    clientTimelineWidth: 0,
    thirdWidth: GANTT_THIRD_COL_WIDTH,
    measuredZeroOverflow: false,
  });
  const calendarRequestsRef = useRef(new Map<string, { target: CalendarMonthTarget; controller: AbortController }>());
  const eligibilityControllerRef = useRef<AbortController | null>(null);
  const caseEligibilityControllerRef = useRef<AbortController | null>(null);

  const invalidateCalendarMonths = useCallback((matches: (target: CalendarMonthTarget) => boolean) => {
    for (const [key, request] of calendarRequestsRef.current) {
      if (!matches(request.target)) continue;
      calendarRequestsRef.current.delete(key);
      request.controller.abort();
    }
    for (const [key, entry] of cache.months) {
      if (matches(entry.target)) cache.months.set(key, { ...entry, invalidated: true });
    }
    setCalendarCache(current => {
      const next = new Map(current);
      for (const [key, entry] of current) {
        if (matches(entry.target)) next.set(key, { ...entry, invalidated: true, retry: 'all' });
      }
      return next;
    });
  }, [cache]);

  useEffect(() => subscribeStaffAvailabilityChanges(staffId => {
    if (!staffList.some(staff => staff.id === staffId)) return;
    invalidateCalendarMonths(target => target.staff.id === staffId);
    setAvailabilityRevision(revision => revision + 1);
  }), [invalidateCalendarMonths, staffList]);

  useLayoutEffect(() => {
    const requests = calendarRequestsRef.current;
    return () => {
      requests.forEach(request => request.controller.abort());
      requests.clear();
    };
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      directoryControllerRef.current?.abort();
      directoryPendingCursorRef.current = null;
      eligibilityControllerRef.current?.abort();
      caseEligibilityControllerRef.current?.abort();
    };
  }, []);

  // 載入服務人員名冊
  const loadDirectory = useCallback(async () => {
    directoryControllerRef.current?.abort();
    const controller = new AbortController();
    directoryControllerRef.current = controller;
    setDirectoryLoading(true);
    setDirectoryError(null);
    setDirectoryNextPageError(null);
    setDirectoryLoadingMore(false);
    directoryPendingCursorRef.current = null;

    try {
      const page = adaptStaffDirectoryPage(
        await loadAllStaffDirectoryPages(
          staffDirectoryClient.queryPage.bind(staffDirectoryClient),
          { pageSize: STAFF_PAGE_SIZE, lifecycleState: 'active' },
          { signal: controller.signal }
        )
      );
      if (!mountedRef.current || controller.signal.aborted) return;
      const sortedStaff = [...page.items].sort(compareStaffUnionNumbers);
      cache.directory.write('active', { staff: sortedStaff, nextCursor: page.nextCursor }, cache.directory.revision);
      setStaffList(sortedStaff);
      setDirectoryNextCursor(page.nextCursor);
      setSelectedStaffId(current => sortedStaff.some(staff => staff.id === current) ? current : sortedStaff[0]?.id ?? null);
    } catch (error) {
      if (!mountedRef.current || controller.signal.aborted) return;
      if (isViewAccessDenied(error)) {
        cache.directory.forget('active');
        setStaffList([]);
        setDirectoryNextCursor(null);
        setSelectedStaffId(null);
      }
      setDirectoryError(error instanceof Error ? error.message : '服務人員摘要載入失敗');
    } finally {
      if (mountedRef.current && !controller.signal.aborted) {
        setDirectoryLoading(false);
      }
    }
  }, [cache]);

  const loadNextDirectoryPage = useCallback(async () => {
    const cursor = directoryNextCursor;
    if (cursor === null || directoryPendingCursorRef.current === cursor) return;
    directoryControllerRef.current?.abort();
    const controller = new AbortController();
    directoryControllerRef.current = controller;
    directoryPendingCursorRef.current = cursor;
    setDirectoryLoadingMore(true);
    setDirectoryNextPageError(null);
    try {
      const page = adaptStaffDirectoryPage(
        await staffDirectoryClient.queryPage(
          { pageSize: STAFF_PAGE_SIZE, afterId: cursor, lifecycleState: 'active' },
          { signal: controller.signal }
        )
      );
      if (!mountedRef.current || controller.signal.aborted || directoryPendingCursorRef.current !== cursor) return;
      const byId = new Map(staffList.map(staff => [staff.id, staff]));
      page.items.forEach(staff => byId.set(staff.id, staff));
      const staff = [...byId.values()].sort(compareStaffUnionNumbers);
      cache.directory.write('active', { staff, nextCursor: page.nextCursor }, cache.directory.revision);
      setStaffList(staff);
      setDirectoryNextCursor(page.nextCursor);
    } catch (error) {
      if (!mountedRef.current || controller.signal.aborted || directoryPendingCursorRef.current !== cursor) return;
      setDirectoryNextPageError(error instanceof Error ? error.message : '下一頁服務人員摘要載入失敗');
    } finally {
      if (mountedRef.current && directoryPendingCursorRef.current === cursor) {
        directoryPendingCursorRef.current = null;
        setDirectoryLoadingMore(false);
      }
    }
  }, [cache, directoryNextCursor, staffList]);

  useEffect(() => {
    const sentinel = directorySentinelRef.current;
    if (activeTab !== 'calendar' || !sentinel || directoryLoading || directoryLoadingMore
      || directoryNextPageError || directoryNextCursor === null) return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) void loadNextDirectoryPage();
    }, { rootMargin: '0px 0px 240px 0px' });
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [activeTab, directoryLoading, directoryLoadingMore, directoryNextPageError, directoryNextCursor, loadNextDirectoryPage]);

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled && !isFresh(cache.directory.read('active'))) void loadDirectory();
    });
    return () => {
      cancelled = true;
      directoryControllerRef.current?.abort();
    };
  }, [cache, loadDirectory]);

  const caseOptionsKey = staffList.map(staff => staff.id).join(',');
  const readCaseOptions = useCallback(async (signal: AbortSignal): Promise<CalendarCaseOptions> => {
    const [summaryPage, coreStagePage, assignmentPages] = await Promise.all([
      loadAllOrderSummaries(
        ordersQueryClient.getOrderSummaries.bind(ordersQueryClient),
        { page_size: 200, lifecycle_scope: 'unfinished' },
        { signal },
      ),
      loadAllCoreStageTimelines(
        { workbench_scope: 'in_progress', page_size: 200 },
        { signal },
      ),
      loadStaffQueries(staffList, signal, staff => staffAssignmentOptionsClient.getStaffAssignmentOptions(staff.id, { signal })),
    ]);
    const summaries: Record<string, OrderSummaryInfo> = {};
    summaryPage.items.forEach(summary => {
      summaries[summary.case_no] = {
        clientName: summary.client_name,
        startDate: summary.actual_start_date ?? summary.start_date,
        endDate: summary.actual_end_date ?? summary.end_date,
      };
    });
    const preDepositCaseNos = new Set(coreStagePage.items
      .filter(timeline => timeline.current_core_stage_ordinal !== null && timeline.current_core_stage_ordinal < 8)
      .map(timeline => timeline.case_no));
    const options = summaryPage.items.flatMap(summary =>
      preDepositCaseNos.has(summary.case_no) && summary.start_date !== null && summary.end_date !== null
        ? [{ caseNo: summary.case_no, label: `${summary.case_no}｜${summary.client_name}｜${summary.start_date}`,
          startDate: summary.start_date, endDate: summary.end_date }]
        : []);
    const staffAssignments = new Map(staffList.map((staff, index) => [staff.id, assignmentPages[index]]));
    return { options, summaries, staffAssignments };
  }, [staffList]);
  const caseOptions = useOperationsQuery({
    cache: cache.options, queryKey: caseOptionsKey, read: readCaseOptions,
    refreshKey: caseOptionsRetryGeneration, enabled: staffList.length > 0 && activeTab === 'calendar',
  });
  const caseOptionsData = caseOptions.snapshot?.data;
  const caseOptionsState: CalendarCaseOptionsState = caseOptionsData
    ? { kind: 'ready', options: caseOptionsData.options }
    : staffList.length === 0 && !directoryLoading
      ? { kind: 'ready', options: [] }
      : caseOptions.status.kind === 'failed'
        ? { kind: 'error', message: caseOptions.status.error instanceof Error
          ? caseOptions.status.error.message : '排查案件選項載入失敗' }
        : { kind: 'loading' };
  const orderSummariesByCaseNo = caseOptionsData?.summaries ?? {};

  useEffect(() => {
    if (activeTab !== 'calendar') return;
    if (caseOptionsState.kind !== 'ready' || !selectedCaseNo.trim()) return;
    if (caseOptionsState.options.some((option) => option.caseNo === selectedCaseNo.trim())) return;
    eligibilityControllerRef.current?.abort();
    setSelectedCaseNo('');
    setEligibilityCaseNo('');
    setEligibilityState({ kind: 'idle' });
  }, [activeTab, caseOptionsState, selectedCaseNo]);

  useEffect(() => {
    caseEligibilityControllerRef.current?.abort();
    const caseNo = selectedCaseNo.trim();
    if (!caseNo || staffList.length === 0) {
      setCaseEligibilityRows({});
      return undefined;
    }
    const controller = new AbortController();
    caseEligibilityControllerRef.current = controller;
    setCaseEligibilityRows(Object.fromEntries(
      staffList.map((staff) => [staff.id, { kind: 'loading' } satisfies CaseEligibilityRowState]),
    ));

    const loadCaseEligibility = async () => {
      const results = await loadStaffQueries(staffList, controller.signal, async (staff) => {
        try {
          const projection = await schedulingEligibilityCollisionClient.query(
            { caseNo, staffId: staff.id, asOf: todayIsoDate() },
            { signal: controller.signal },
          );
          return {
            staffId: staff.id,
            state: { kind: 'ready', data: adaptSchedulingEligibilityCollision(projection) } satisfies CaseEligibilityRowState,
          };
        } catch (error) {
          return {
            staffId: staff.id,
            state: { kind: 'error', message: eligibilityErrorMessage(error) } satisfies CaseEligibilityRowState,
          };
        }
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      setCaseEligibilityRows(Object.fromEntries(results.map((result) => [result.staffId, result.state])));
    };

    queueMicrotask(() => void loadCaseEligibility());
    return () => controller.abort();
  }, [selectedCaseNo, staffList, availabilityRevision]);

  const range = useMemo(() => monthRange(month), [month]);

  const readHolidays = useCallback(async (signal: AbortSignal) => {
    const result = await holidayClient.query({ from_date: range.rangeStart, to_date: range.rangeEnd }, { signal });
    return result.holidays;
  }, [range]);
  const holidays = useOperationsQuery({
    cache: cache.holidays, queryKey: range.rangeStart, read: readHolidays,
    refreshKey: holidayReload, enabled: activeTab === 'calendar',
  });
  const monthHolidays = holidays.snapshot?.data ?? EMPTY_HOLIDAYS;
  const holidayLoading = holidays.status.kind === 'loading';
  const holidayError = holidays.status.kind === 'failed'
    ? (holidays.status.error instanceof Error ? holidays.status.error.message : '無法讀取國定假日。')
    : null;

  const queryEligibility = useCallback(async (overrideCaseNo?: string, overrideStaffId?: number | null) => {
    const caseNo = (overrideCaseNo ?? eligibilityCaseNo ?? selectedCaseNo).trim();
    const staffId = overrideStaffId !== undefined ? overrideStaffId : selectedStaffId;
    if (staffId === null || !caseNo) return;
    eligibilityControllerRef.current?.abort();
    const controller = new AbortController();
    eligibilityControllerRef.current = controller;
    setEligibilityState({ kind: 'loading', caseNo });
    try {
      const projection = await schedulingEligibilityCollisionClient.query(
        { caseNo, staffId, asOf: todayIsoDate() },
        { signal: controller.signal }
      );
      if (controller.signal.aborted || !mountedRef.current) return;
      setEligibilityState({ kind: 'ready', data: adaptSchedulingEligibilityCollision(projection) });
    } catch (error) {
      if (controller.signal.aborted || !mountedRef.current) return;
      setEligibilityState({ kind: 'error', message: eligibilityErrorMessage(error) });
    }
  }, [eligibilityCaseNo, selectedCaseNo, selectedStaffId]);

  useEffect(() => {
    if (!collisionDrawerOpen || selectedStaffId === null) return;
    const caseToInspect = eligibilityCaseNo.trim() || selectedCaseNo.trim();
    if (caseToInspect) {
      void queryEligibility(caseToInspect, selectedStaffId);
    }
  }, [collisionDrawerOpen, selectedStaffId, eligibilityCaseNo, selectedCaseNo, queryEligibility, availabilityRevision]);

  const taipeiToday = todayIsoDate();
  const [taipeiYear, taipeiMonth, taipeiDay] = taipeiToday.split('-');

  const thirdSegments = useMemo(
    () => buildYearThirdAxis(month, taipeiToday, monthHolidays),
    [month, taipeiToday, monthHolidays],
  );

  const todayAxisPercent = useMemo(() => {
    if (month.year !== Number(taipeiYear)) return null;
    return dateToYearAxisPercent(taipeiToday, month.year, false);
  }, [month.year, taipeiYear, taipeiToday]);

  const syncScrollMetrics = useCallback(() => {
    const body = calendarBodyScrollRef.current;
    const header = calendarHeaderScrollRef.current;
    if (!body || !header || body.scrollWidth <= 0 || body.clientWidth <= 0) return;
    const staffWidth = header.querySelector('.gantt-staff-header-cell')?.getBoundingClientRect().width || 260;
    const thirdWidth = header.querySelector('.gantt-third-header-col')?.getBoundingClientRect().width || GANTT_THIRD_COL_WIDTH;
    const max = Math.max(0, body.scrollWidth - body.clientWidth);
    const ratio = Math.min(1, body.clientWidth / body.scrollWidth);
    setScrollMetrics({
      max,
      thumbWidth: Math.max(64, Math.round(ratio * Math.max(300, body.clientWidth - staffWidth - 100))),
      clientTimelineWidth: Math.max(0, body.clientWidth - staffWidth),
      thirdWidth,
      measuredZeroOverflow: max === 0,
    });
    setScrollLeftValue(body.scrollLeft);
  }, []);

  useLayoutEffect(() => {
    const body = calendarBodyScrollRef.current;
    if (!body || activeTab !== 'calendar') return;
    syncScrollMetrics();
    const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(syncScrollMetrics) : null;
    observer?.observe(body);
    window.addEventListener('resize', syncScrollMetrics);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', syncScrollMetrics);
    };
  }, [syncScrollMetrics, activeTab, staffList.length]);

  const applyHorizontalScroll = useCallback((nextLeft: number) => {
    const body = calendarBodyScrollRef.current;
    const header = calendarHeaderScrollRef.current;
    const max = body && body.scrollWidth > 0 && body.clientWidth > 0
      ? Math.max(0, body.scrollWidth - body.clientWidth)
      : GANTT_TOTAL_THIRDS * GANTT_THIRD_COL_WIDTH;
    const clamped = Math.max(0, Math.min(max, nextLeft));
    if (body) body.scrollLeft = clamped;
    if (header) header.scrollLeft = clamped;
    setScrollLeftValue(clamped);
  }, []);

  const markCalendarPositioned = () => {
    const body = calendarBodyScrollRef.current;
    if (!body) return;
    restoreHorizontalScroll.current = undefined;
    pendingTodayScrollRef.current = null;
    positionedCalendarRef.current = { body, month };
  };
  const scrollCalendarManually = (left: number) => {
    markCalendarPositioned();
    applyHorizontalScroll(left);
  };

  const stepScrollByThird = (deltaThirds: number) => {
    const current = calendarBodyScrollRef.current?.scrollLeft ?? scrollLeftValue;
    scrollCalendarManually(current + deltaThirds * scrollMetrics.thirdWidth);
  };

  const visibleMonthRange = useMemo(() => {
    const { clientTimelineWidth, thirdWidth } = scrollMetrics;
    const monthWidth = thirdWidth * 3;
    const startMonth = clientTimelineWidth > 0
      ? Math.max(1, Math.min(12, Math.floor(scrollLeftValue / monthWidth) + 1))
      : month.month;
    const endMonth = clientTimelineWidth > 0
      ? Math.max(startMonth, Math.min(12, Math.ceil((scrollLeftValue + clientTimelineWidth) / monthWidth)))
      : startMonth;
    return {
      startMonth,
      endMonth,
      label: startMonth === endMonth ? `目前可視：${startMonth}月` : `目前可視：${startMonth}月 ～ ${endMonth}月`,
    };
  }, [month.month, scrollLeftValue, scrollMetrics]);

  useLayoutEffect(() => {
    if (activeTab !== 'calendar') return;
    const body = calendarBodyScrollRef.current;
    const header = calendarHeaderScrollRef.current;
    if (!body?.clientWidth || !header) return;
    const positioned = positionedCalendarRef.current;
    if (positioned?.body === body && positioned.month === month) return;

    let left = restoreHorizontalScroll.current;
    if (pendingTodayScrollRef.current === month) {
      const today = header.querySelector<HTMLElement>(`[data-date="${taipeiToday}"]`);
      const staffColumn = header.querySelector<HTMLElement>('.gantt-staff-header-cell');
      if (!today || !staffColumn) return;
      const staffWidth = staffColumn.getBoundingClientRect().width;
      const todayRect = today.getBoundingClientRect();
      if (todayRect.width <= 0 || body.clientWidth <= staffWidth) return;
      left = todayRect.left - header.getBoundingClientRect().left + header.scrollLeft
        - staffWidth - (body.clientWidth - staffWidth - todayRect.width) / 2;
    } else {
      if (body.scrollWidth <= body.clientWidth) return;
      const thirdWidth = header.querySelector('.gantt-third-header-col')?.getBoundingClientRect().width || GANTT_THIRD_COL_WIDTH;
      left ??= (month.month - 1) * 3 * thirdWidth - 20;
    }
    restoreHorizontalScroll.current = undefined;
    pendingTodayScrollRef.current = null;
    positionedCalendarRef.current = { body, month };
    applyHorizontalScroll(left);
  }, [activeTab, applyHorizontalScroll, directoryLoading, month, scrollMetrics.clientTimelineWidth, staffList.length, taipeiToday]);

  const { startMonth, endMonth } = visibleMonthRange;
  const diagnosticMonth = month.month >= startMonth && month.month <= endMonth ? month.month : startMonth;
  const calendarTargets = useMemo(() => {
    const targets = new Map<string, CalendarMonthTarget>();
    if (activeTab !== 'calendar') return targets;
    const viewportMonths = Array.from({ length: endMonth - startMonth + 1 }, (_, offset) => startMonth + offset);
    const prioritizedMonths = [diagnosticMonth, ...viewportMonths.filter(value => value !== diagnosticMonth)];
    for (const targetMonth of prioritizedMonths) {
      for (const staff of staffList) {
        targets.set(calendarMonthKey(staff.id, month.year, targetMonth), { staff, year: month.year, month: targetMonth });
      }
    }
    return targets;
  }, [activeTab, diagnosticMonth, startMonth, endMonth, month.year, staffList]);

  useEffect(() => {
    if (activeTab !== 'calendar') return;
    const refreshVisibleMonths = () => {
      if (document.visibilityState !== 'visible') return;
      invalidateCalendarMonths(target => calendarTargets.has(calendarMonthKey(target.staff.id, target.year, target.month)));
    };
    document.addEventListener('visibilitychange', refreshVisibleMonths);
    return () => document.removeEventListener('visibilitychange', refreshVisibleMonths);
  }, [activeTab, calendarTargets, invalidateCalendarMonths]);

  const calendarAccessedAt = useMemo(() => Date.now(), [calendarTargets]);
  const monthRefresh = (entry: CalendarMonthCacheEntry | undefined): 'all' | 'failed' | undefined => {
    if (!entry || entry.invalidated) return 'all';
    const expiredOnAccess = entry.checkedAt < calendarAccessedAt && calendarAccessedAt - entry.updatedAt >= ADMIN_VIEW_FRESH_MS;
    if (expiredOnAccess) return 'all';
    return entry.retry;
  };

  useLayoutEffect(() => {
    const requests = calendarRequestsRef.current;
    for (const [key, request] of requests) {
      if (calendarTargets.has(key)) continue;
      requests.delete(key);
      request.controller.abort();
    }

    for (const [key, target] of calendarTargets) {
      if (requests.size >= 3) break;
      const cached = calendarCache.get(key);
      const refresh = monthRefresh(cached);
      if (requests.has(key) || !refresh) continue;
      const request = { target, controller: new AbortController() };
      requests.set(key, request);
      queueMicrotask(() => {
        const { signal } = request.controller;
        if (signal.aborted) return;
        const retryPartial = refresh === 'failed' ? cached?.result : undefined;
        void loadCalendarMonth(target, signal, retryPartial).then(result => {
          if (signal.aborted || requests.get(key) !== request) return;
          requests.delete(key);
          const checkedAt = Date.now();
          const failed = calendarMonthFailed(result);
          const entry: CalendarMonthCacheEntry = { target, result, checkedAt, invalidated: false,
            updatedAt: failed ? cached?.updatedAt ?? checkedAt : checkedAt,
            previous: failed && cached && !(result.canonicalDenied && result.historicalDenied)
              ? calendarMonthDisplay(cached) : undefined };
          keepRecent(cache.months, key, entry, CALENDAR_MONTH_CACHE_LIMIT);
          setCalendarCache(current => {
            const next = new Map(current);
            // Keep the visible months in the mounted calendar even when the
            // number of staff exceeds the cross-route cache limit.
            for (const storedKey of next.keys()) {
              if (!calendarTargets.has(storedKey) && !cache.months.has(storedKey)) next.delete(storedKey);
            }
            return next.set(key, entry);
          });
        });
      });
    }
  }, [cache, calendarCache, calendarTargets, calendarAccessedAt]);

  const calendarMonthsByStaff = useMemo(() => {
    const entries = new Map<number, Map<number, CalendarMonthResult>>();
    for (const entry of calendarCache.values()) {
      const { target } = entry;
      if (target.year !== month.year) continue;
      let staffMonths = entries.get(target.staff.id);
      if (!staffMonths) {
        staffMonths = new Map();
        entries.set(target.staff.id, staffMonths);
      }
      staffMonths.set(target.month, calendarMonthDisplay(entry));
    }
    return entries;
  }, [calendarCache, month.year]);

  const getCalendarMonth = useCallback((staffId: number, targetMonth: number): CalendarMonthState => {
    const key = calendarMonthKey(staffId, month.year, targetMonth);
    return calendarCache.get(key)?.result ?? { kind: calendarTargets.has(key) ? 'loading' : 'unloaded' };
  }, [calendarCache, calendarTargets, month.year]);

  const filteredStaff = useMemo(() => {
    const keyword = searchKeyword.toLowerCase();
    return staffList.filter(staff => {
      if (keyword && !staff.displayName.toLowerCase().includes(keyword)
        && !(staff.unionNo ?? '').toLowerCase().includes(keyword)) return false;
      if (statusFilter === 'all') return true;
      const state = calendarMonthsByStaff.get(staff.id)?.get(diagnosticMonth);
      return state?.row.kind === 'loaded' && matchesSchedulingFilter(state.row.row, statusFilter);
    });
  }, [staffList, searchKeyword, statusFilter, calendarMonthsByStaff, diagnosticMonth]);

  const selectedStaffMonth = selectedStaffId === null ? null : getCalendarMonth(selectedStaffId, diagnosticMonth);
  const selectedStaffRow = selectedStaffMonth?.kind === 'settled' ? selectedStaffMonth.row : null;
  const selectedMonths = selectedStaffId === null
    ? [] : Array.from({ length: endMonth - startMonth + 1 }, (_, offset) => getCalendarMonth(selectedStaffId, startMonth + offset));
  const selectedRangeEmpty = selectedMonths.length > 0 && selectedMonths.every(entry => entry.kind === 'settled'
    && entry.row.kind === 'empty' && entry.historicalError === null && entry.overlays.length === 0
    && !entry.monthly?.days.some(day => day.status !== 'available'));
  const failedCalendarStaff = new Set<number>();
  let calendarLoading = false;
  let calendarUpdating = false;
  let oldestFailedSnapshot: number | undefined;
  for (const [key, target] of calendarTargets) {
    const cached = calendarCache.get(key);
    if (!cached) calendarLoading = true;
    else if (monthRefresh(cached)) calendarUpdating = true;
    else if (calendarMonthFailed(cached.result)) {
      failedCalendarStaff.add(target.staff.id);
      if (cached.previous) oldestFailedSnapshot = Math.min(oldestFailedSnapshot ?? cached.updatedAt, cached.updatedAt);
    }
  }
  const eligibilityResult = eligibilityState.kind === 'ready'
    ? eligibilityDisplay(eligibilityState.data)
    : null;

  const activeCaseOption = caseOptionsState.kind === 'ready'
    ? caseOptionsState.options.find((option) => option.caseNo === selectedCaseNo.trim())
    : undefined;
  const collisionStaff = staffList.find((staff) => staff.id === selectedStaffId);
  const collisionStaffLabel = collisionStaff ? staffDisplayLabel(collisionStaff.unionNo, collisionStaff.displayName) : null;
  const candidateCase = activeCaseOption && activeCaseOption.caseNo === eligibilityCaseNo ? activeCaseOption : null;
  const caseDemandMonths = useMemo(() => Array.from({ length: 12 }, (_, index) =>
    visibleCaseInterval(activeCaseOption, { year: month.year, month: index + 1 }),
  ).filter(interval => interval !== null), [activeCaseOption, month.year]);
  const visibleInterval = caseDemandMonths.find(interval => interval.month === month.month);
  const ghostSummary = activeCaseOption
    ? `${activeCaseOption.startDate} ～ ${activeCaseOption.endDate}`
    : '';
  const isMatchingGhostMonth = visibleInterval !== undefined;
  const [ghostYear = 0, ghostMonth = 0] = activeCaseOption?.startDate.split('-').map(Number) ?? [];
  const firstDemandMonth = caseDemandMonths[0] ?? { year: ghostYear, month: ghostMonth };

  const handleOpenStaffGhostDrawer = (staff: StaffDirectoryCardViewModel) => {
    setSelectedStaffId(staff.id);
    const caseToInspect = selectedCaseNo.trim() || eligibilityCaseNo.trim();
    setEligibilityCaseNo(caseToInspect);
    setCandidatePoolSuccess(null);
    setCandidatePoolError(null);
    setCollisionDrawerOpen(true);
  };

  const handleAddToCandidatePool = async () => {
    const caseNo = eligibilityCaseNo.trim() || selectedCaseNo.trim();
    if (!activeCaseOption || activeCaseOption.caseNo !== caseNo || selectedStaffId === null || candidatePoolAdding) return;

    setCandidatePoolAdding(true);
    setCandidatePoolSuccess(null);
    setCandidatePoolError(null);

    try {
      await candidateContactPoolClient.addCandidates(caseNo, [
        {
          staff_id: selectedStaffId,
          start_date: activeCaseOption.startDate,
          end_date: activeCaseOption.endDate,
        },
      ]);
      views.invalidateWorkbench();
      const staffObj = staffList.find((s) => s.id === selectedStaffId);
      setCandidatePoolSuccess({ caseNo, message: `🎉 已成功將 ${staffDisplayLabel(staffObj?.unionNo, staffObj?.displayName ?? '姓名未設定')} 加入案件 #${caseNo} 的候選人聯繫名冊！` });
    } catch (caught) {
      setCandidatePoolError(
        caught instanceof ApiHttpError
          ? `[${caught.code}] ${caught.message}`
          : caught instanceof Error
          ? caught.message
          : '加入候選池失敗。'
      );
    } finally {
      setCandidatePoolAdding(false);
    }
  };

  const prevMonthName = `${month.month === 1 ? 12 : month.month - 1}月`;
  const nextMonthName = `${month.month === 12 ? 1 : month.month + 1}月`;

  const retryFailedCalendarRows = () => {
    setCalendarCache(current => {
      const next = new Map(current);
      for (const key of calendarTargets.keys()) {
        const failed = current.get(key);
        if (failed && calendarMonthFailed(failed.result)) next.set(key, { ...failed, retry: 'failed' });
      }
      return next;
    });
  };

  return (
    <div data-surface-id="scheduling.page" className="scheduling-gantt-page">
      {/* Page Header */}
      <ManagementPageHeader title="📅 排班日曆與調度" description="查看每月檔期；需要安排案件時，展開案件排查。" />

      {/* Sticky Tabs Bar */}
      <nav className="scheduling-tab-bar" aria-label="排班工作區">
        <button
          data-surface-id="scheduling.tab.calendar"
          className={`scheduling-tab-btn ${activeTab === 'calendar' ? 'active' : ''}`}
          aria-current={activeTab === 'calendar' ? 'page' : undefined}
          onClick={() => { if (('calendar') !== activeTab) requestLeave(() => setActiveTab('calendar')); }}
        >
          📅 排班月曆
        </button>
        <button
          data-surface-id="scheduling.tab.holidays"
          className={`scheduling-tab-btn ${activeTab === 'holidays' ? 'active' : ''}`}
          onClick={() => { if (('holidays') !== activeTab) requestLeave(() => setActiveTab('holidays')); }}
        >
          🗓️ 國定假日政策
        </button>
      </nav>

      {activeTab === 'calendar' && (
        <section
          className="gantt-hero-card"
          data-surface-id="scheduling.calendar"
          aria-label="排班甘特月曆與服務人員檔期"
        >
          {/* Top Control Bar: Month Switcher + Search + Filters */}
          <section className="gantt-matrix-header-bar" aria-label="月曆查詢控制">
            {/* Left: Year & Month Navigator & Today */}
            <div className="gantt-month-navigator">
              <div className="month-pill-group">
                <button
                  type="button"
                  className="month-nav-arrow"
                  aria-label="查看上一年"
                  onClick={() => setMonth((value) => ({ year: value.year - 1, month: value.month }))}
                >
                  ◀ {month.year - 1}年
                </button>
                <span className="current-month-display">
                  {month.year} 年 {month.month}月
                </span>
                <button
                  type="button"
                  className="month-nav-arrow"
                  aria-label="查看下一年"
                  onClick={() => setMonth((value) => ({ year: value.year + 1, month: value.month }))}
                >
                  {month.year + 1}年 ▶
                </button>
              </div>

              <div className="month-pill-group">
                <button
                  type="button"
                  data-control-id="scheduling.calendar.previous-month"
                  className="month-nav-arrow"
                  aria-label="查看上個月"
                  onClick={() => setMonth((value) => moveMonth(value, -1))}
                >
                  ◀ {prevMonthName}
                </button>
                <button
                  type="button"
                  data-control-id="scheduling.calendar.next-month"
                  className="month-nav-arrow"
                  aria-label="查看下個月"
                  onClick={() => setMonth((value) => moveMonth(value, 1))}
                >
                  {nextMonthName} ▶
                </button>
              </div>

              <button
                type="button"
                className="gantt-today-btn"
                data-control-id="scheduling.calendar.today"
                onClick={() => {
                  const todayMonth = currentMonth();
                  pendingTodayScrollRef.current = todayMonth;
                  setMonth(todayMonth);
                }}
              >
                🗓 今天 ({Number(taipeiMonth)}/{Number(taipeiDay)})
              </button>
            </div>

            {/* Right: Search + Filter Chips */}
            <div className="gantt-filter-controls">
              <div className="gantt-search-box">
                <span>🔍</span>
                <input
                  type="text"
                  placeholder="按月嫂姓名或編號..."
                  value={searchKeyword}
                  onChange={(e) => setSearchKeyword(e.target.value)}
                />
                {searchKeyword && (
                  <button type="button" onClick={() => setSearchKeyword('')}>✕</button>
                )}
              </div>

              <div className="gantt-status-pills">
                <button
                  type="button"
                  className={`gantt-pill ${statusFilter === 'all' ? 'active' : ''}`}
                  onClick={() => setStatusFilter('all')}
                >
                  全部月嫂 ({staffList.length})
                </button>
                <button
                  type="button"
                  className={`gantt-pill ${statusFilter === 'active' ? 'active' : ''}`}
                  onClick={() => setStatusFilter('active')}
                >
                  🟢 正常履約中
                </button>
                <button
                  type="button"
                  className={`gantt-pill ${statusFilter === 'waiting' ? 'active' : ''}`}
                  onClick={() => setStatusFilter('waiting')}
                >
                  🟡 待派單／排班緩衝期
                </button>
                <button
                  type="button"
                  className={`gantt-pill ${statusFilter === 'leave' ? 'active' : ''}`}
                  onClick={() => setStatusFilter('leave')}
                >
                  🟣 請假/留停
                </button>
              </div>
            </div>
          </section>

          {/* Quick Month Jump Row */}
          <div className="gantt-month-jump-row" aria-label="月份快速定位">
            <span className="gantt-month-jump-label">快速定位月份：</span>
            {Array.from({ length: 12 }, (_, index) => {
              const targetMonth = index + 1;
              const isSelected = targetMonth === month.month;
              const isInView = targetMonth >= visibleMonthRange.startMonth && targetMonth <= visibleMonthRange.endMonth;
              const isCurrentRealMonth = month.year === Number(taipeiYear) && targetMonth === Number(taipeiMonth);
              return (
                <button
                  key={targetMonth}
                  type="button"
                  className={`month-jump-pill ${isSelected ? 'active' : ''} ${isInView ? 'is-in-view' : ''} ${isCurrentRealMonth ? 'is-current-month' : ''}`}
                  onClick={() => setMonth(value => ({ year: value.year, month: targetMonth }))}
                >
                  {targetMonth}月
                </button>
              );
            })}
          </div>

          <details className="gantt-case-checks" open={selectedCaseNo ? true : undefined}>
            <summary>案件排查<span>{selectedCaseNo ? `目前案件：${selectedCaseNo}` : '查詢可排人選與檔期衝突'}</span></summary>
          <div className="gantt-case-projection-bar">
            <div className="gantt-case-selector-row">
              <span style={{ fontSize: '0.92rem', fontWeight: 750, color: '#9a3412' }}>
                🔮 選擇排查案件：
              </span>
              <select
                className="gantt-case-select"
                value={selectedCaseNo}
                onChange={(e) => {
                  const val = e.target.value;
                  setSelectedCaseNo(val);
                  setEligibilityCaseNo(val);
                  setCandidatePoolSuccess(null);
                  setCandidatePoolError(null);
                  setEligibilityState({ kind: 'idle' });
                  const option = caseOptionsState.kind === 'ready'
                    ? caseOptionsState.options.find((item) => item.caseNo === val)
                    : undefined;
                  if (option) {
                    const [year, targetMonth] = option.startDate.split('-').map(Number);
                    if (year !== month.year || targetMonth !== month.month) {
                      setMonth({ year, month: targetMonth });
                    }
                  }
                }}
                aria-label="資格查詢案件編號"
                disabled={caseOptionsState.kind !== 'ready' || caseOptionsState.options.length === 0}
              >
                <option value="">
                  {caseOptionsState.kind === 'loading'
                    ? '正在載入合法案件…'
                    : caseOptionsState.kind === 'error'
                      ? '案件選項載入失敗'
                      : caseOptionsState.options.length === 0
                        ? '目前沒有可排查案件'
                        : '請選擇排查案件'}
                </option>
                {caseOptionsState.kind === 'ready' && caseOptionsState.options.map((option) => (
                  <option key={option.caseNo} value={option.caseNo}>{option.label}</option>
                ))}
              </select>
              {caseOptionsData && caseOptions.status.kind === 'loading' && <span role="status">正在更新案件選項…</span>}
              {caseOptions.status.kind === 'failed' && (
                <>
                {caseOptions.snapshot && <span role="alert">案件選項更新失敗，顯示 {viewTimestamp(caseOptions.snapshot.updatedAt)} 的選項。</span>}
                <button
                  type="button"
                  className="btn-secondary-action"
                  onClick={() => {
                    cache.options.invalidate();
                    setCaseOptionsRetryGeneration((generation) => generation + 1);
                  }}
                >
                  重新載入案件選項
                </button>
                </>
              )}
            </div>

            {selectedCaseNo && (
              <>
                {activeCaseOption ? <div className="gantt-case-info-pill">
                  <span>📅 服務日期：</span>
                  <strong>{ghostSummary}</strong>
                  {!isMatchingGhostMonth && <span style={{ color: '#b45309', marginLeft: '6px' }}>
                    （案件服務月份與目前月曆不同）
                  </span>}
                </div> : <div className="gantt-case-info-pill">請點選月嫂列查詢服務日期與檔期衝突。</div>}

                {activeCaseOption && !isMatchingGhostMonth && (
                  <button
                    type="button"
                    className="btn-secondary-action"
                    onClick={() => setMonth({ year: firstDemandMonth.year, month: firstDemandMonth.month })}
                    style={{ padding: '5px 12px', fontSize: '0.82rem', borderRadius: '8px', border: '1px solid', fontWeight: 700 }}
                  >
                    👉 跳轉至 {firstDemandMonth.month} 月排查視圖
                  </button>
                )}

                <button
                  type="button"
                  className="gantt-clear-case-btn"
                  onClick={() => {
                    setSelectedCaseNo('');
                    setEligibilityCaseNo('');
                    setEligibilityState({ kind: 'idle' });
                    setCandidatePoolSuccess(null);
                    setCandidatePoolError(null);
                  }}
                  title="清除案件，回復純排班視圖"
                >
                  ✕ 清除案件
                </button>
              </>
            )}
          </div>
          </details>

          {/* Full Legend Bar */}
          <section className="gantt-legend-bar-rich" aria-label="排班檔期圖例">
            <div className="legend-item">
              <span className="legend-badge active" />
              <span>正式服務履約</span>
            </div>
            <div className="legend-item">
              <span className="legend-badge buffer" />
              <span>7 天排班緩衝期</span>
            </div>
            <div className="legend-item">
              <span className="legend-badge deposit" />
              <span>等待定金確認，檔期暫時保留</span>
            </div>
            <div className="legend-item">
              <span className="legend-badge leave" />
              <span>突發請假待代班</span>
            </div>
            {selectedCaseNo && isMatchingGhostMonth && (
              <div className="legend-item" style={{ background: '#fff7ed', padding: '2px 8px', borderRadius: '6px', border: '1px dashed #ea580c' }}>
                <span className="legend-badge projection" />
                <span style={{ color: '#c2410c', fontWeight: 700 }}>
                  🔮 洽談案件預留區間 ({selectedCaseNo})
                </span>
              </div>
            )}
            <div className="legend-item">
              <span className="legend-badge today" />
              <span>今日 ({Number(taipeiToday.slice(5, 7))}/{Number(taipeiToday.slice(8, 10))})</span>
            </div>
          </section>

          {/* Status Notifications */}
          {directoryLoading && (
            <div className="scheduling-status" role="status">{directory ? '正在更新服務人員摘要…' : '正在載入服務人員摘要…'}</div>
          )}
          {directoryError && (
            <div className="scheduling-status error" role="alert">
              {directoryError}
              {directory && <span> 顯示 {viewTimestamp(directory.updatedAt)} 的服務人員摘要。</span>}
              <button onClick={() => void loadDirectory()}>重試摘要查詢</button>
            </div>
          )}
          {calendarLoading && (
            <div className="scheduling-status" role="status">正在載入排班月曆…</div>
          )}
          {calendarUpdating && <div className="scheduling-status" role="status">正在更新排班月曆。標示「更新中」的月份仍可能顯示上次查詢的班次。</div>}
          {selectedRangeEmpty && !calendarLoading && !calendarUpdating && failedCalendarStaff.size === 0 && (
            <div className="scheduling-status">目前範圍沒有排班資料。</div>
          )}
          {selectedStaffRow?.kind === 'terms_incomplete' && (
            <div className="scheduling-status error" role="alert" style={{ background: '#fffbeb', borderColor: '#f59e0b', color: '#b45309' }}>
              該服務人員所屬訂單的每日服務時段尚未完整。請在「待辦看板」開啟本案，再選「編輯客戶與訂單資料」核對服務時段。
            </div>
          )}
          {holidayLoading && <p role="status">{holidays.snapshot ? '正在更新當月國定假日…' : '正在讀取當月國定假日…'}</p>}
          {holidayError && <p role="alert">國定假日標示載入失敗：{holidayError}
            {holidays.snapshot && <> 顯示 {viewTimestamp(holidays.snapshot.updatedAt)} 的資料。</>}
            <button type="button" onClick={() => setHolidayReload(value => value + 1)}>重新讀取假日</button>
          </p>}
          {!holidayLoading && !holidayError && monthHolidays.length === 0 && <p className="scheduling-status">本月沒有已匯入的國定假日資料。</p>}
          {failedCalendarStaff.size > 0 && (
            <div className="scheduling-status error" role="alert">
              {`${failedCalendarStaff.size} 位服務人員的排班資料載入失敗，請查看各列狀態後重試。`}
              {oldestFailedSnapshot !== undefined && <span> 部分顯示 {viewTimestamp(oldestFailedSnapshot)} 起的排班資料。</span>}
              <button
                type="button"
                data-control-id="scheduling.calendar.retry"
                onClick={retryFailedCalendarRows}
              >
                重試月曆查詢
              </button>
            </div>
          )}
          {/* Multi-Caregiver Gantt Chart Matrix Table */}
          <>
            <p className="gantt-scroll-guidance" id="gantt-scroll-guidance">
              全年度 12 個月 × 上／中／下旬三等份（共 36 欄）；利用下方凍結左右滑軌或上方月份按鈕即可連貫瀏覽跨月檔期。
            </p>
            <div
              className="gantt-matrix-frame"
              data-surface-id="scheduling.calendar.grid"
              style={{ '--gantt-day-count': thirdSegments.length } as React.CSSProperties}
            >
              <div
                ref={calendarHeaderScrollRef}
                className="gantt-matrix-sticky-header"
                data-surface-id="scheduling.calendar.date-header"
              >
                <div className="gantt-matrix-header-inner">
                  <div className="gantt-staff-header-cell">
                    <strong>月嫂名冊 ｜ 檔期診斷</strong>
                    <small>每格約 9～11 天（上／中／下旬）</small>
                  </div>
                  <div className="gantt-timeline-header-stack">
                    <div className="gantt-months-header-row">
                      {Array.from({ length: 12 }, (_, idx) => {
                        const monthNum = idx + 1;
                        const isSelectedMonth = monthNum === month.month;
                        const isRealCurrentMonth = month.year === Number(taipeiYear) && monthNum === Number(taipeiMonth);
                        return (
                          <div
                            key={`${month.year}-m-${monthNum}`}
                            className={`gantt-month-group-col ${isSelectedMonth ? 'active-month' : ''} ${isRealCurrentMonth ? 'is-current-month' : ''}`}
                          >
                            <span>{month.year}年 {monthNum}月</span>
                            {isRealCurrentMonth ? (
                              <span className="gantt-month-group-badge">本月</span>
                            ) : isSelectedMonth ? (
                              <span className="gantt-month-group-badge selected">查詢月</span>
                            ) : null}
                          </div>
                        );
                      })}
                    </div>
                    <div className="gantt-thirds-header-row">
                      {thirdSegments.map((seg) => (
                        <div
                          key={seg.key}
                          className={`gantt-day-header-col gantt-third-header-col ${seg.thirdIndex === 2 ? 'is-month-end' : ''} ${seg.isActiveMonth ? 'is-active-month' : ''} ${seg.containsToday ? 'today' : ''} ${seg.holidayNames.length > 0 ? 'holiday' : ''}`}
                          data-date={seg.todayDateStr}
                          title={`${seg.startDate} ～ ${seg.endDate}${seg.holidayNames.length > 0 ? `｜${seg.holidayNames.join('、')}` : ''}`}
                        >
                          <div className="gantt-third-title">
                            <span>{seg.monthThirdLabel}</span>
                            {seg.containsToday && <span className="gantt-today-pill">今日</span>}
                          </div>
                          <span className="gantt-third-dates">{seg.rangeLabel}</span>
                          {seg.holidayNames.length > 0 && (
                            <span className="gantt-holiday-name">{seg.holidayNames.join('、')}</span>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                </div>
              </div>

              <div
                ref={calendarBodyScrollRef}
                className="gantt-matrix-scroll-wrapper"
                tabIndex={0}
                aria-describedby="gantt-scroll-guidance"
                onScroll={(event) => {
                  const nextLeft = event.currentTarget.scrollLeft;
                  if (nextLeft !== 0) markCalendarPositioned();
                  if (calendarHeaderScrollRef.current) {
                    calendarHeaderScrollRef.current.scrollLeft = nextLeft;
                  }
                  setScrollLeftValue(nextLeft);
                  if (scrollMetrics.clientTimelineWidth === 0) syncScrollMetrics();
                }}
              >
                <div className="gantt-matrix-table">
                {!directoryLoading && filteredStaff.length === 0
                  && (statusFilter === 'all' || (!calendarLoading && !calendarUpdating && failedCalendarStaff.size === 0)) && (
                  <div className="scheduling-status">
                    {staffList.length === 0 ? '目前沒有可顯示的服務人員摘要。' : '目前範圍沒有排班資料。'}
                  </div>
                )}
                {/* Staff Rows */}
                {filteredStaff.map((staff) => {
                  const monthState = getCalendarMonth(staff.id, diagnosticMonth);
                  const row = monthState.kind === 'settled' ? monthState.row : undefined;
                  const staffEligibility = caseEligibilityRows[staff.id];
                  const caseEligibility = staffEligibility?.kind === 'ready' && staffEligibility.data.caseNo !== activeCaseOption?.caseNo
                    ? undefined : staffEligibility;
                  const caseOutcome = caseDemandMonths.length > 0 ? fullIntervalOutcome(caseEligibility) : undefined;
                  const diagnostic = !caseOutcome && monthState.kind === 'unloaded'
                    ? { tone: 'unavailable', text: '尚未載入' }
                    : getStaffDiagnosticBadge(row, caseOutcome);
                  const monthSpans: GanttSpan[] = [];
                  const allRanges = new Map<string, HistoricalCaseRanges | null>();
                  for (const [targetMonth, entry] of calendarMonthsByStaff.get(staff.id) ?? []) {
                    if (entry.kind !== 'settled') continue;
                    const enrichmentContext: SpanEnrichmentContext = {
                      year: month.year, month: targetMonth, orderSummariesByCaseNo,
                      staffAssignments: caseOptionsData?.staffAssignments.get(staff.id) ?? [],
                      projectionAssignments: entry.canonical?.assignments ?? [],
                    };
                    const merged = mergeStaffCalendarDays(entry.monthly, entry.canonical, staff.id, month.year, targetMonth);
                    monthSpans.push(...monthlyShiftSpans(merged, enrichmentContext));
                    for (const [caseNo, ranges] of entry.ranges) {
                      if (ranges || !allRanges.has(caseNo)) allRanges.set(caseNo, ranges);
                    }
                  }
                  const uniqueSpans = new Map<string, GanttSpan>();
                  for (const span of monthSpans) {
                    const key = [span.shift?.status, span.caseText, span.shift?.assignment_id,
                      span.shift?.lock_id, span.shift?.unavailability_block_id,
                      span.visualStartDate, span.visualEndDate, span.dailyTimeText, span.statusLabel].join('|');
                    if (!uniqueSpans.has(key)) uniqueSpans.set(key, { ...span, id: key, lane: undefined });
                  }
                  const assignmentSpanCounts = new Map<number, number>();
                  for (const span of uniqueSpans.values()) {
                    const assignmentId = span.shift?.assignment_id;
                    if (span.assignmentRange && assignmentId != null) {
                      assignmentSpanCounts.set(assignmentId, (assignmentSpanCounts.get(assignmentId) ?? 0) + 1);
                    }
                  }
                  const positionedSpans = [...uniqueSpans.values()].map((span) => {
                    const assignmentId = span.shift?.assignment_id;
                    if (!span.assignmentRange || assignmentId == null || assignmentSpanCounts.get(assignmentId) !== 1) return span;
                    return { ...span, visualStartDate: span.assignmentRange.start, visualEndDate: span.assignmentRange.end };
                  });
                  const spans = showHistoricalCaseRanges(positionedSpans, allRanges);
                  if (activeCaseOption) {
                    spans.push(...caseShiftSpans(
                      activeCaseOption,
                      caseDemandMonths,
                      caseEligibility,
                      Math.max(-1, ...spans.map(span => span.lane ?? 0)) + 1,
                    ));
                  }
                  const spanHeight = Math.max(60, ...spans.map(span => ((span.lane ?? 0) + 1) * 52 + 8));
                  const historicalOverlayError = monthState.kind === 'settled' ? monthState.historicalError : null;

                  return (
                    <div
                      key={staff.id}
                      data-staff-id={staff.id}
                      data-case-start-day={visibleInterval?.startDay}
                      data-case-end-day={visibleInterval?.endDay}
                      data-case-outcome={caseOutcome}
                      className={`gantt-staff-matrix-row ${selectedStaffId === staff.id ? 'highlighted' : ''}`}
                      data-surface-id="scheduling.calendar.row"
                      onClick={() => {
                        if (selectedCaseNo) {
                          handleOpenStaffGhostDrawer(staff);
                        } else {
                          setSelectedStaffId(staff.id);
                        }
                      }}
                    >
                      {/* Left: Staff Identity Card */}
                      <div className="gantt-staff-info-cell">
                        <div className="staff-name-line">
                          <span className="staff-avatar">👤</span>
                          <strong>{staffDisplayLabel(staff.unionNo, staff.displayName)}</strong>
                        </div>
                        <div aria-label="可見月份載入狀態">
                          {Array.from({ length: endMonth - startMonth + 1 }, (_, offset) => {
                            const targetMonth = startMonth + offset;
                            const state = getCalendarMonth(staff.id, targetMonth);
                            const cachedMonth = calendarCache.get(calendarMonthKey(staff.id, month.year, targetMonth));
                            let text: string;
                            if (state.kind === 'unloaded') text = '尚未載入';
                            else if (state.kind === 'loading') text = '載入中';
                            else if (cachedMonth && monthRefresh(cachedMonth)) {
                              const shown = calendarMonthDisplay(cachedMonth);
                              text = shown.canonical || shown.monthly ? '更新中，顯示上次資料' : '更新中';
                            } else if (calendarMonthFailed(state)) {
                              const previous = cachedMonth?.previous;
                              const showingPrevious = (!state.canonical && !state.canonicalDenied && previous?.canonical)
                                || (!state.monthly && !state.historicalDenied && previous?.monthly);
                              const failureLabel = state.canonical || state.monthly ? '部分載入失敗' : '載入失敗';
                              text = showingPrevious ? `${failureLabel}，含上次資料，可重試` : `${failureLabel}，可重試`;
                            } else {
                              text = (state.canonical?.days.some(day => day.entries.length > 0)
                                || state.monthly?.days.some(day => day.status !== 'available'))
                                ? '已載入' : '已查無班';
                            }
                            return <small key={targetMonth}>{targetMonth}月：{text} </small>;
                          })}
                        </div>
                        {historicalOverlayError && <small className="historical-overlay-error" role="status">歷史指派區間未載入：{historicalOverlayError}</small>}
                        <div
                          className={`staff-diagnostic-tag tag-${diagnostic.tone}`}
                          title={row?.kind === 'error' ? row.message : undefined}
                        >
                          {diagnostic.text}
                        </div>
                        {selectedCaseNo && (
                          <button
                            type="button"
                            className="btn-secondary-action"
                            aria-label={`檢查 ${staff.displayName} 的資格與檔期`}
                            onClick={(event) => {
                              event.stopPropagation();
                              handleOpenStaffGhostDrawer(staff);
                            }}
                          >
                            檢查資格與檔期
                          </button>
                        )}
                      </div>

                      {/* Right: Gantt 36-Thirds Timeline Canvas */}
                      <div className="gantt-days-timeline-cell">
                        <div className="gantt-timeline-grid-bg">
                          {thirdSegments.map((seg) => (
                            <div
                              key={seg.key}
                              className={`gantt-grid-col ${seg.thirdIndex === 2 ? 'is-month-end' : ''} ${seg.isActiveMonth ? 'active-month-col' : ''} ${seg.containsToday ? 'today-col' : ''} ${seg.holidayNames.length > 0 ? 'holiday-col' : ''}`}
                            />
                          ))}
                        </div>
                        {todayAxisPercent !== null && (
                          <div
                            className="gantt-today-vertical-line"
                            style={{ left: `${todayAxisPercent}%` }}
                            aria-hidden="true"
                          />
                        )}

                        {/* Continuous Visual Gantt Blocks */}
                        <div className="gantt-spans-layer" style={{ height: spanHeight }}>
                          {spans.map((sp) => {
                            const leftPercent = dateToYearAxisPercent(sp.visualStartDate, month.year, false);
                            const endPercent = dateToYearAxisPercent(sp.visualEndDate, month.year, true);
                            const widthPercent = Math.max(sp.caseProjection ? 0 : 0.5, endPercent - leftPercent);
                            const titleParts = [
                              sp.clientName,
                              sp.caseText,
                              sp.dateRangeText,
                              sp.dailyTimeText,
                              sp.statusLabel ? `(${sp.statusLabel})` : null,
                            ].filter(Boolean);
                            const caseNo = sp.shift?.case_no;
                            const opensConflict = !sp.shift && Boolean(selectedCaseNo);
                            return (
                              <button
                                type="button"
                                disabled={!caseNo && !opensConflict}
                                key={sp.id}
                                className={`gantt-span-bar span-${sp.tone} ${sp.caseProjection ? `span-case-${sp.caseProjection}` : ''} ${selectedCaseNo && sp.tone !== 'historical' ? 'span-ghost-clickable' : ''}`}
                                data-start-day={sp.startDay}
                                data-end-day={sp.endDay}
                                data-start-date={sp.caseProjection ? sp.visualStartDate : undefined}
                                data-end-date={sp.caseProjection ? sp.visualEndDate : undefined}
                                style={{
                                  left: `${leftPercent}%`,
                                  width: `${widthPercent}%`,
                                  top: `${(sp.lane ?? 0) * 52 + 7}px`,
                                }}
                                title={titleParts.join('｜')}
                                onClick={(event) => {
                                  event.stopPropagation();
                                  if (caseNo) {
                                    const target = new URLSearchParams({ case: caseNo, work: 'service' });
                                    window.location.hash = `#order-workbench-v2?${target}`;
                                  } else if (opensConflict) {
                                    handleOpenStaffGhostDrawer(staff);
                                  }
                                }}
                              >
                                <div className="span-line-primary">
                                  {sp.icon && <span className="span-icon">{sp.icon} </span>}
                                  {sp.clientName && (
                                    <>
                                      <span className="span-client-name">{sp.clientName}</span>
                                      <span className="span-sep">｜</span>
                                    </>
                                  )}
                                  <span className="span-case-name">{sp.caseText}</span>
                                  {sp.statusLabel && (
                                    <small className="span-status-sub"> ({sp.statusLabel})</small>
                                  )}
                                </div>
                                {(sp.dateRangeText || sp.dailyTimeText) && (
                                  <div className="span-line-secondary">
                                    {sp.dateRangeText && <span className="span-date-range">📅 {sp.dateRangeText}</span>}
                                    {sp.dailyTimeText && <span className="span-daily-time">　⏰ {sp.dailyTimeText}</span>}
                                  </div>
                                )}
                              </button>
                            );
                          })}
                        </div>
                      </div>
                    </div>
                  );
                })}
                </div>
              </div>

              {/* Sticky Bottom Horizontal Scroll Rail */}
              <div className="gantt-scroll-rail" data-surface-id="scheduling.calendar.scroll-rail">
                <div className="gantt-rail-meta">
                  <button
                    type="button"
                    className="gantt-rail-step-btn"
                    onClick={() => stepScrollByThird(-1)}
                    aria-label="往左捲動一旬"
                  >
                    ◀ 上一旬
                  </button>
                  <span className="gantt-rail-visible-range">
                    📍 {visibleMonthRange.label}
                  </span>
                  <button
                    type="button"
                    className="gantt-rail-step-btn"
                    onClick={() => stepScrollByThird(1)}
                    aria-label="往右捲動一旬"
                  >
                    下一旬 ▶
                  </button>
                </div>
                <div className="gantt-rail-slider-wrap">
                  <div className="gantt-rail-months-ticks" aria-hidden="true">
                    {Array.from({ length: 12 }, (_, idx) => (
                      <span key={idx + 1}>{idx + 1}月</span>
                    ))}
                  </div>
                  <input
                    type="range"
                    className="gantt-scroll-rail-slider"
                    aria-label="左右捲動排班日曆"
                    min={0}
                    max={scrollMetrics.max}
                    value={Math.min(scrollLeftValue, scrollMetrics.max)}
                    disabled={scrollMetrics.measuredZeroOverflow}
                    onChange={(event) => scrollCalendarManually(Number(event.target.value))}
                    style={{ '--gantt-thumb-width': `${scrollMetrics.thumbWidth}px` } as React.CSSProperties}
                  />
                </div>
              </div>
            </div>
          </>
          {!directoryLoading && directoryNextCursor !== null && (
            <div ref={directorySentinelRef} className="scheduling-status" data-control-id="scheduling.staff.next-page">
              {directoryNextPageError ? (
                <div role="alert">
                  <p>更多月嫂暫時無法載入，已載入的班表仍可查看。</p>
                  <button type="button" onClick={() => void loadNextDirectoryPage()}>重試載入月嫂</button>
                </div>
              ) : (
                <p role="status">{directoryLoadingMore ? '正在載入更多月嫂…' : '向下捲動會自動載入更多月嫂。'}</p>
              )}
            </div>
          )}
        </section>
      )}

      {activeTab === 'holidays' && (
        <HolidayPolicyWorkspace onHolidayChanged={invalidateHolidays} />
      )}
      {/* 🔮 洽談檔期衝突檢測 暨 媒合排查 Slide-over Drawer (Unified wide size) */}
      <Drawer
        isOpen={collisionDrawerOpen}
        onClose={() => setCollisionDrawerOpen(false)}
        title={candidateCase && collisionStaffLabel
          ? `案件 #${candidateCase.caseNo} × 月嫂 ${collisionStaffLabel} 需求與檔期排查`
          : '需求與檔期排查'}
        size="wide"
      >
        <div className="collision-drawer-content">
          {candidateCase && collisionStaffLabel ? <div style={{ padding: '16px 20px', background: 'linear-gradient(135deg, #fff7ed 0%, #ffedd5 100%)', border: '1.5px solid #fed7aa', borderRadius: '14px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '12px', boxShadow: '0 2px 8px rgba(234, 88, 12, 0.05)' }}>
            <div>
              <strong style={{ fontSize: '1rem', color: '#9a3412', display: 'flex', alignItems: 'center', gap: '6px' }}>
                👥 媒合候選人推薦工作池
              </strong>
              <p style={{ margin: '4px 0 0', fontSize: '0.84rem', color: '#7c2d12' }}>
                將 <strong>{collisionStaffLabel}</strong> 推薦加入案件 <strong>#{candidateCase.caseNo}</strong> 的候選人聯繫名單。
              </p>
            </div>
            <button
              type="button"
              className="btn-primary-action"
              data-control-id="scheduling.candidate-pool.add"
              disabled={candidatePoolAdding}
              onClick={() => void handleAddToCandidatePool()}
              style={{ padding: '9px 18px', fontSize: '0.92rem', borderRadius: '8px', boxShadow: '0 2px 8px rgba(255, 127, 80, 0.25)' }}
            >
              {candidatePoolAdding ? '⏳ 加入中…' : '➕ 立即加入該訂單的候選池'}
            </button>

            {candidatePoolSuccess && (
              <div className="leave-substitution-notice success" style={{ flexBasis: '100%', marginTop: '6px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '8px' }}>
                <span>{candidatePoolSuccess.message}</span>
                <button
                  type="button"
                  className="scheduling-action"
                  onClick={() => {
                    setCollisionDrawerOpen(false);
                    window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(candidatePoolSuccess.caseNo)}&work=matching`;
                  }}
                  style={{ padding: '5px 12px', fontSize: '0.82rem', border: 'none', borderRadius: '6px', cursor: 'pointer', fontWeight: 700 }}
                >
                  👉 前往「待辦看板」開啟媒合工作與 LINE 推播
                </button>
              </div>
            )}

            {candidatePoolError && (
              <div className="leave-substitution-notice error" role="alert" style={{ flexBasis: '100%', marginTop: '6px' }}>
                {candidatePoolError}
              </div>
            )}
          </div> : <p>{!candidateCase ? '請先選擇排查案件。' : '請先選擇服務人員。'}</p>}

          {/* Top Query & Staff Selector Bar */}
          <div className="collision-drawer-query-bar">
            <div style={{ flex: '1 1 200px' }}>
              <label style={{ display: 'block', fontSize: '0.82rem', fontWeight: 700, color: '#57423b', marginBottom: '4px' }}>
                排查案件
              </label>
              <select
                aria-label="資格查詢案件編號"
                data-control-id="scheduling.eligibility.case-select"
                value={eligibilityCaseNo}
                onChange={(event) => {
                  eligibilityControllerRef.current?.abort();
                  setEligibilityCaseNo(event.target.value);
                  setSelectedCaseNo(event.target.value);
                  setEligibilityState({ kind: 'idle' });
                }}
                disabled={caseOptionsState.kind !== 'ready' || caseOptionsState.options.length === 0}
                style={{ width: '100%', padding: '9px 12px', borderRadius: '8px', border: '1px solid #dec0b6', fontSize: '0.9rem' }}
              >
                <option value="">請選擇正式案件</option>
                {caseOptionsState.kind === 'ready' && caseOptionsState.options.map((option) => (
                  <option key={option.caseNo} value={option.caseNo}>{option.label}</option>
                ))}
              </select>
            </div>

            <div style={{ flex: '1 1 220px' }}>
              <label style={{ display: 'block', fontSize: '0.82rem', fontWeight: 700, color: '#57423b', marginBottom: '4px' }}>
                欲排班服務人員
              </label>
              <select
                aria-label="服務人員"
                data-control-id="scheduling.eligibility.staff-select"
                value={selectedStaffId ?? ''}
                onChange={(event) => setSelectedStaffId(event.target.value ? Number(event.target.value) : null)}
                style={{ width: '100%', padding: '9px 12px', borderRadius: '8px', border: '1px solid #dec0b6', fontSize: '0.9rem' }}
              >
                <option value="">請選擇服務人員</option>
                {staffList.map((staff) => (
                  <option key={staff.id} value={staff.id}>
                    {staffDisplayLabel(staff.unionNo, staff.displayName)}
                  </option>
                ))}
              </select>
            </div>

            <div style={{ alignSelf: 'flex-end' }}>
              <button
                type="button"
                className="btn-primary-action"
                data-control-id="scheduling.eligibility.query"
                aria-describedby="scheduling-eligibility-guidance"
                disabled={!eligibilityCaseNo.trim() || selectedStaffId === null || eligibilityState.kind === 'loading'}
                onClick={() => void queryEligibility()}
                style={{ padding: '9px 20px', minHeight: '40px', fontSize: '0.92rem' }}
              >
                {eligibilityState.kind === 'loading' ? '⏳ 檢測中…' : '🔍 重新檢測'}
              </button>
            </div>
          </div>

          {/* 5:5 Split Grid */}
          <div className="collision-drawer-grid">
            {/* Left Column: 📋 客戶需求 ✕ 月嫂條件與偏好比對 */}
            <div className="collision-panel-card">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '12px' }}>
                <h3 style={{ margin: 0, fontSize: '1.05rem', fontWeight: 700, color: '#9a3412', display: 'flex', alignItems: 'center', gap: '6px' }}>
                  📋 客戶需求 ✕ 月嫂偏好與條件比對
                </h3>
                <span className="contract-status-pill active" style={{ fontSize: '0.8rem' }}>
                  多維度媒合檢核
                </span>
              </div>

              <p style={{ margin: '0 0 14px 0', fontSize: '0.84rem', color: '#74593f', lineHeight: 1.5 }}>
                依據案件登記需求（地點、時段、餐點、特殊技能、寵物）與月嫂履歷偏好即時比對。
              </p>

              {eligibilityState.kind === 'ready' ? (
                <div style={{ overflowX: 'auto' }}>
                  <table className="matching-criteria-table">
                    <thead>
                      <tr>
                        <th style={{ width: '32%' }}>檢核項目</th>
                        <th>正式查詢結果</th>
                      </tr>
                    </thead>
                    <tbody>
                      {eligibilityState.data.qualificationChecks.map((check) => (
                        <tr key={check.code}>
                          <td>
                            <div style={{ fontWeight: 700, color: '#1e1b19', display: 'flex', alignItems: 'center', gap: '4px' }}>
                              <span>📋</span>
                              <span>{qualificationCheckLabel(check.code)}</span>
                            </div>
                            <span className={`criteria-match-pill ${check.status === 'pass' ? 'match' : check.status === 'fail' ? 'mismatch' : 'partial'}`} style={{ marginTop: '4px' }}>
                              {qualificationStatusLabel(check.status)}
                            </span>
                          </td>
                          <td style={{ fontSize: '0.84rem', color: '#4b5563', lineHeight: 1.4 }}>
                            {businessSchedulingDetail(check.detail)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div style={{ padding: '36px 16px', textAlign: 'center', color: '#8b7169', fontSize: '0.88rem', background: '#fffcfb', borderRadius: '10px', border: '1px dashed #dec0b6' }}>
                  請在上方選擇案件與服務人員，再點選「重新檢測」。
                </div>
              )}
            </div>

            {/* Right Column: 🛡️ 接單資格與檔期衝突判定 */}
            <div className="collision-panel-card">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '12px' }}>
                <h3 style={{ margin: 0, fontSize: '1.05rem', fontWeight: 700, color: '#9a3412' }}>
                  🛡️ 檔期衝突與 7 天排班緩衝期判定
                </h3>
                {eligibilityState.kind === 'ready' && (
                  <span className="contract-status-pill active" style={{ fontSize: '0.8rem' }}>
                    已依正式資料檢查
                  </span>
                )}
              </div>

              <p style={{ margin: '0 0 14px 0', fontSize: '0.84rem', color: '#74593f', lineHeight: 1.5 }}>
                依據服務人員排班履約、請假留停、既有訂單與 7 天排班緩衝期即時檢核。
              </p>

              {eligibilityState.kind === 'idle' && (
                <div style={{ padding: '36px 16px', textAlign: 'center', color: '#8b7169', fontSize: '0.88rem', background: '#fffcfb', borderRadius: '10px', border: '1px dashed #dec0b6' }}>
                  請在上方確認案件與服務人員，再點選「重新檢測」。
                </div>
              )}

              {eligibilityState.kind === 'loading' && (
                <div style={{ padding: '36px 16px', textAlign: 'center', color: '#ff7f50', fontSize: '0.88rem', background: '#fffcfb', borderRadius: '10px' }}>
                  ⏳ 正在查詢案件 {eligibilityState.caseNo} 的資格與檔期衝突…
                </div>
              )}

              {eligibilityState.kind === 'error' && (
                <div className="leave-substitution-notice error" role="alert" style={{ margin: '8px 0' }}>
                  ❌ 資格／檔期查詢失敗：{eligibilityState.message}
                </div>
              )}

              {eligibilityState.kind === 'ready' && eligibilityResult && (
                <div id="scheduling-eligibility-guidance" data-surface-id="scheduling.eligibility-collision" aria-live="polite">
                  {/* 3-Status Summary Badges */}
                  <div className="collision-status-group">
                    <div className="collision-badge-item">
                      <span className="badge-label">接單資格</span>
                      <span className={`badge-val ${eligibilityResult.eligibility.includes('符合') ? 'pass' : 'fail'}`}>
                        {eligibilityResult.eligibility}
                      </span>
                    </div>

                    <div className="collision-badge-item">
                      <span className="badge-label">檔期狀態</span>
                      <span className={`badge-val ${eligibilityResult.outcome === 'available' ? 'pass' : eligibilityResult.outcome === 'hard_conflict' ? 'fail' : 'warn'}`}>
                        {eligibilityResult.availability}
                      </span>
                    </div>

                    <div className="collision-badge-item">
                      <span className="badge-label">覆蓋狀態</span>
                      <span className={`badge-val ${eligibilityResult.coverage.includes('完整') ? 'pass' : 'warn'}`}>
                        {eligibilityResult.coverage}
                      </span>
                    </div>
                  </div>

                  {/* 衝突與異常明細 */}
                  {eligibilityState.data.collisions.length > 0 ? (
                    <div className={eligibilityResult.outcome === 'hard_conflict' ? 'collision-alert-box' : 'collision-warn-box'}>
                      <div style={{ fontWeight: 750, fontSize: '0.88rem', marginBottom: '8px' }}>
                        ⚠️ 發現 {eligibilityState.data.collisions.length} 處檔期衝突 / 需確認事項：
                      </div>
                      <ul style={{ margin: 0, paddingLeft: '20px', fontSize: '0.84rem' }}>
                        {eligibilityState.data.collisions.map((collision, index) => {
                          const servicePeriod = calendarServicePeriod(collision.service_start_at, collision.service_end_at);
                          return <li key={`${collision.source_identity}-${index}`} style={{ marginBottom: '4px' }}>
                            <strong>[{collisionSeverityLabel(collision.severity)}] {collisionKindLabel(collision.kind)}</strong>
                            {'：'}{businessSchedulingDetail(collision.detail)}
                            {collision.collision_date && `｜影響日期 ${collision.collision_date}`}
                            {collision.case_no && `｜來源案件 ${collision.case_no}`}
                            {servicePeriod && `｜來源班次 ${servicePeriod.full}`}
                          </li>;
                        })}
                      </ul>
                    </div>
                  ) : eligibilityResult.outcome === 'available' ? (
                    <div className="collision-success-box">
                      ✅ 檔期檢查通過：該時段無重疊訂單或 7 天緩衝期衝突。
                    </div>
                  ) : <div className="collision-warn-box">{eligibilityResult.availability}</div>}

                  {/* 資格檢查不通過項目 */}
                  {eligibilityState.data.qualificationChecks.some((c) => c.status !== 'pass') && (
                    <div className="collision-warn-box">
                      <div style={{ fontWeight: 750, color: '#92400e', fontSize: '0.88rem', marginBottom: '6px' }}>
                        📋 資格待補正項目：
                      </div>
                      <ul style={{ margin: 0, paddingLeft: '20px', color: '#78350f', fontSize: '0.84rem' }}>
                        {eligibilityState.data.qualificationChecks
                          .filter((c) => c.status !== 'pass')
                          .map((check) => (
                            <li key={check.code} style={{ marginBottom: '4px' }}>
                              <strong>{qualificationCheckLabel(check.code)} ({qualificationStatusLabel(check.status)})</strong>：{businessSchedulingDetail(check.detail)}
                            </li>
                          ))}
                      </ul>
                    </div>
                  )}

                  {eligibilityState.data.dataNote && (
                    <p role="status" style={{ fontSize: '0.82rem', color: '#74593f', marginTop: '8px' }}>
                      💡 註記：{eligibilityState.data.dataNote}
                    </p>
                  )}
                  {eligibilityResult.needsCorrection && (
                    <p role="status" style={{ fontSize: '0.82rem', color: '#b45309', marginTop: '6px' }}>
                      資料待補正：請依上方「需補齊」與資格檢查的項目處理。案件資料可在「待辦看板」開啟本案核對，月嫂資料可在月嫂詳情的「完整資格主檔」核對。處理後再點選「重新檢測」。
                    </p>
                  )}
                </div>
              )}
            </div>
          </div>
        </div>
      </Drawer>
    </div>
  );
};

function LegacySchedulingLink({ caseNo, request }: { caseNo: string; request?: string | null }) {
  const [state, setState] = useState<
    { kind: 'loading' | 'blocked' } | { kind: 'handover'; item: ServiceStartView }
  >({ kind: 'loading' });

  useEffect(() => {
    const controller = new AbortController();
    const requestId = Number(request);
    if (!caseNo || (request !== undefined
      && (!request || !/^[1-9][0-9]*$/.test(request) || !Number.isSafeInteger(requestId)))) {
      setState({ kind: 'blocked' });
      return;
    }

    async function resolve() {
      if (request !== undefined) {
        const item = await serviceStartClient.detail(requestId);
        if (controller.signal.aborted) return;
        if (item.request_id !== requestId || item.case_no !== caseNo) throw new Error('case mismatch');
        if (item.workflow_kind === 'handover') {
          setState({ kind: 'handover', item });
          return;
        }
      }
      const plan = await ordersQueryClient.getAssignmentPlan(caseNo, { signal: controller.signal });
      if (controller.signal.aborted) return;
      if (plan.case_no !== caseNo) throw new Error('case mismatch');
      const capability = plan.assignments.some(item => item.official_service_dates.length > 0)
        ? 'system.administration' : 'line.matching.override';
      if (!sessionClient.getUser()?.capabilities.includes(capability)) throw new Error('schedule permission missing');
      const target = new URLSearchParams({ case: caseNo, work: 'service', staffing: 'upcoming' });
      window.location.replace(`#order-workbench-v2?${target}`);
    }
    void resolve().catch(() => {
      if (!controller.signal.aborted) setState({ kind: 'blocked' });
    });
    return () => controller.abort();
  }, [caseNo, request]);

  return <main className="scheduling-gantt-page">
    <ManagementPageHeader title={state.kind === 'handover' ? '服務中換人' : '案件排班'}>
      <a href="#scheduling">返回排班月曆</a>
    </ManagementPageHeader>
    {state.kind === 'loading' && <p role="status">正在確認案件…</p>}
    {state.kind === 'blocked' && <p role="alert">無法確認案件或排班權限，請從案件工作區開啟。</p>}
    {state.kind === 'handover' && <ServiceStartSubstituteWorkbench initial={state.item} />}
  </main>;
}

export const SchedulingPage: React.FC = () => {
  const [hash, setHash] = useState(window.location.hash);
  useEffect(() => {
    const update = () => setHash(window.location.hash);
    window.addEventListener('hashchange', update);
    return () => window.removeEventListener('hashchange', update);
  }, []);
  const query = hash.split('?')[1] ?? '';
  const params = new URLSearchParams(query);
  const tab = params.get('tab');
  if (tab === 'coordination' || tab === 'leave_sub') {
    const request = tab === 'coordination' && params.getAll('request').length === 1
      ? params.get('request') : null;
    return <LegacySchedulingLink key={hash} caseNo={canonicalCaseNoFromQuery(query)}
      request={tab === 'coordination' ? request : undefined} />;
  }
  return tab === 'handover' ? <ServiceHandoverPage key={hash} /> : <SchedulingWorkbench />;
};

export default SchedulingPage;
