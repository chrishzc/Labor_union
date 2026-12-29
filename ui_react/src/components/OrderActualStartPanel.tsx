import './OrderActionPanels.css';
import { useUnsavedDraft } from './UnsavedChanges';
import { useRef as useValidationRef } from 'react';
import { useSaveValidation } from './useSaveValidation';
import { useEffect, useMemo, useRef, useState, useSyncExternalStore, type FC } from 'react';
import { ordersQueryClient } from '../api/orders/order_query_client';
import { useStaffIdentityDirectory, useStaffIdentityLabels } from './StaffIdentityProvider';
import { OrderReadOnlyServiceDateCalendar, OrderServiceDateCalendar } from './OrderServiceDateCalendar';
import { shiftCalendarDate } from '../../../line/static/service-date-calendar.js';
import type { ActualStart } from '../api/orders/order_query_schemas';
import {
  orderActualStartClient,
  type ActualStartPreview,
  type ActualStartScheduleConflict,
} from '../api/orders/order_actual_start_client';
import { OrderMutationError, formatOrderMutationError, isDefinitiveOrderMutationRejection } from '../api/orders/order_mutation_errors';
import { ApiDecodeError, ApiHttpError } from '../api/shared/typed_errors';
import { orderMutationFlowStore, type ActualStartCommand } from '../adapters/orders/order_mutation_flow_store';
import { actualStartPreviewInputDate, resetServiceDateHours, resetServiceDateSummary, saveServiceDateReset } from '../adapters/orders/service_date_start_flow';

interface Props {
  caseNo: string;
  onObserved?: (operation: 'date_only' | 'reschedule') => void;
  onBusyChange?: (busy: boolean) => void;
  onOpenServiceDates?: () => void;
  onLeavePending?: () => void;
  autoLoad?: boolean;
  staffNames?: Readonly<Record<number, string>>;
  onEditStateChange?: (state: { dirty: boolean; busy: boolean }) => void;
}
type Phase = 'idle' | 'loading' | 'previewing' | 'applying' | 'outcome_unknown' | 'observation_failed' | 'observed';
const subscribeActualStart = (listener: () => void) => orderMutationFlowStore.subscribe(listener);
function actualStartFriendlyMessage(caught: unknown): string | undefined {
  if (caught instanceof OrderMutationError || caught instanceof ApiHttpError) {
    switch (caught.code) {
      case 'service_time_terms_incomplete':
        return '本案缺少每日服務時段。請先到「服務條件」補齊起訖時間，再預覽實際開始日。';
      case 'actual_start_staff_schedule_conflict':
        return '新排班與月嫂的其他班次重疊。請調整日期或時段後，再預覽排班。';
      case 'actual_start_staff_ineligible_blocked':
        return '目前的月嫂不符合這次排班條件。請先核對案件的月嫂指派，再預覽排班。';
      case 'scheduling_service_dates_invalid':
      case 'actual_start_confirmed_dates_invalid':
        return '正式服務日期不完整或與新班表不符。請先核對「服務日期」，再預覽排班。';
      case 'service_data_locked':
        return '服務資料已鎖定，不能從這裡更改實際開始日。請先確認案件狀態或使用可用的正式更正入口。';
    }
  }
  return undefined;
}

function actualStartErrorMessage(caught: unknown, fallback: string): string {
  if (caught instanceof ApiDecodeError) return `${formatOrderMutationError(caught)}${fallback}`;
  return formatOrderMutationError(caught, { friendlyMessage: actualStartFriendlyMessage(caught) })
    ?? (caught instanceof Error ? caught.message : fallback);
}

export const OrderActualStartPanel: FC<Props> = ({ caseNo, onObserved, onBusyChange, onOpenServiceDates, onLeavePending, autoLoad = false, staffNames = {}, onEditStateChange }) => {
  const staffIdentity = useStaffIdentityLabels();
  const staffDirectory = useStaffIdentityDirectory();
  const [query, setQuery] = useState<ActualStart | null>(null);
  const [date, setDate] = useState('');
  const [reason, setReason] = useState('');
  const saveValidation = useSaveValidation();
  const saveFieldRef = useValidationRef<HTMLInputElement>(null);
  const [preview, setPreview] = useState<ActualStartPreview | null>(null);
  const [draftDates, setDraftDates] = useState<Record<string, string[]>>({});
  const [checkedDates, setCheckedDates] = useState<string[]>();
  const [staffOverrides, setStaffOverrides] = useState<Record<string, number>>({});
  const [substituteStaffId, setSubstituteStaffId] = useState('');
  const [phase, setPhase] = useState<Phase>('idle');
  const [error, setError] = useState<string | null>(null);
  const [missingAssignments, setMissingAssignments] = useState(false);
  const flow = useSyncExternalStore(subscribeActualStart, () => orderMutationFlowStore.getActualStart(caseNo));
  const inFlight = useRef(new Set<string>());
  const sequence = useRef(0);
  const observationSequence = useRef(0);
  const mounted = useRef(true);
  const activeCaseNo = useRef(caseNo);
  const flowPhase = flow?.status;
  const reset = preview?.service_date_adjustment_reset;
  const assignments = preview?.operation === 'reschedule' ? preview.scheduling.assignments : [];
  const conflicts: readonly ActualStartScheduleConflict[] =
    preview?.operation === 'reschedule' ? (preview.conflicts ?? []) : [];
  const canApply = preview?.operation === 'reschedule'
    ? preview.can_apply !== false && conflicts.length === 0 && Boolean(preview.preview_fingerprint)
    : true;
  const hasStaffOverrides = Object.keys(staffOverrides).length > 0;
  const availableStaffOptions = useMemo(() => {
    const merged = new Map<number, string>();
    if (staffDirectory) {
      for (const [id, person] of staffDirectory.people.entries()) {
        merged.set(id, staffIdentity.label(id, person.name, person.unionNo));
      }
    }
    for (const [rawId, name] of Object.entries(staffNames)) {
      const id = Number(rawId);
      if (Number.isInteger(id) && id > 0 && !merged.has(id)) {
        merged.set(id, name);
      }
    }
    return [...merged.entries()]
      .sort(([leftId], [rightId]) => staffIdentity.compare(leftId, rightId))
      .map(([id, label]) => ({ id, label }));
  }, [staffDirectory, staffIdentity, staffNames]);
  const substituteOptions = useMemo(() => {
    if (conflicts.length === 0) return availableStaffOptions;
    const conflictingIds = new Set(conflicts.map((item) => item.staff_id));
    const filtered = availableStaffOptions.filter((option) => !conflictingIds.has(option.id));
    return filtered.length > 0 ? filtered : availableStaffOptions;
  }, [availableStaffOptions, conflicts]);
  const conflictDates = useMemo(
    () => [...new Set(conflicts.map((item) => item.date))].sort(),
    [conflicts],
  );
  const datesFor = (assignment: (typeof assignments)[number]) =>
    draftDates[assignment.candidate_key] ?? assignment.service_dates;
  const selectedDates = assignments.flatMap(datesFor);
  const previewDayCount = assignments.reduce((total, assignment) => total + assignment.service_dates.length, 0);
  const lastSelectableDate = date
    ? shiftCalendarDate('9999-12-24', -(previewDayCount * 4 + 30)) < date
      ? '9999-12-24'
      : shiftCalendarDate(date, previewDayCount * 4 + 30)
    : '';
  const edited = assignments.some((assignment) =>
    datesFor(assignment).join() !== assignment.service_dates.join());
  const validSelection = assignments.every((assignment) =>
    datesFor(assignment).length === assignment.service_dates.length)
    && selectedDates.every((day, index) => day >= date && day > (selectedDates[index - 1] ?? ''));
  const unresolved = flowPhase === 'applying' || flowPhase === 'outcome_unknown' || flowPhase === 'observation_failed' || flowPhase === 'observing'
    || phase === 'applying' || phase === 'outcome_unknown' || phase === 'observation_failed';
  const busy = unresolved || phase === 'loading' || phase === 'previewing';
  const requestPending = flowPhase === 'applying' || flowPhase === 'observing'
    || phase === 'loading' || phase === 'previewing' || phase === 'applying';
  useEffect(() => { onBusyChange?.(unresolved); }, [unresolved, onBusyChange]);
  useEffect(() => {
    const previousCaseNo = activeCaseNo.current;
    if (previousCaseNo !== caseNo) {
      observationSequence.current += 1;
      inFlight.current.delete(previousCaseNo);
      const saved = orderMutationFlowStore.getActualStart(previousCaseNo);
      if (saved?.status === 'observing' && saved.receipt && !saved.command.resetPreview) {
        orderMutationFlowStore.setActualStart(previousCaseNo, {
          ...saved, status: 'observation_failed', error: '實際開始日回讀尚未完成，請只重新讀取結果。',
        });
      }
    }
    activeCaseNo.current = caseNo;
    sequence.current += 1;
    setQuery(null); setDate(''); setReason(''); setPreview(null); setDraftDates({}); setCheckedDates(undefined);
    setStaffOverrides({}); setSubstituteStaffId(''); setPhase('idle'); setError(null); setMissingAssignments(false);
  }, [caseNo]);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      sequence.current += 1;
      observationSequence.current += 1;
      const saved = orderMutationFlowStore.getActualStart(activeCaseNo.current);
      if (saved?.status === 'observing' && saved.receipt && !saved.command.resetPreview) {
        orderMutationFlowStore.setActualStart(activeCaseNo.current, {
          ...saved, status: 'observation_failed', error: '實際開始日回讀尚未完成，請只重新讀取結果。',
        });
      }
      onBusyChange?.(false);
    };
  }, [onBusyChange]);
  const isActive = (request: number, requestCaseNo: string) => mounted.current && activeCaseNo.current === requestCaseNo && sequence.current === request;

  const load = async () => {
    if (unresolved) return;
    if (flow?.status === 'observed') orderMutationFlowStore.clearActualStart(caseNo);
    const request = ++sequence.current;
    setPhase('loading'); setError(null); setPreview(null); setDraftDates({}); setCheckedDates(undefined);
    setStaffOverrides({}); setSubstituteStaffId(''); setMissingAssignments(false);
    try {
      const data = await ordersQueryClient.getActualStart(caseNo);
      if (data.case_no !== caseNo) throw new Error('實際開始日查詢案件識別不一致。');
      if (!isActive(request, caseNo)) return;
      setQuery(data); setDate(data.current_actual_start_date ?? data.planned_start_date); setPhase('idle');
    } catch (caught) {
      if (isActive(request, caseNo)) { setQuery(null); setError(caught instanceof Error ? caught.message : '實際開始日查詢失敗。'); setPhase('idle'); }
    }
  };

  useEffect(() => { if (autoLoad) void load(); }, [caseNo, autoLoad]);
  useEffect(() => {
    onEditStateChange?.({
      dirty: edited || hasStaffOverrides || (preview !== null && checkedDates !== undefined)
        || (query !== null && date !== (query.current_actual_start_date ?? query.planned_start_date)),
      busy,
    });
  }, [query, date, busy, edited, hasStaffOverrides, preview, checkedDates, onEditStateChange]);

  const confirm = async () => {
    if (!query || query.service_data_locked || busy) return;
    if (!saveValidation.validate([{ value: date, label: '更正實際開始日期', ref: saveFieldRef }])) return;
    if (orderMutationFlowStore.getActualStart(caseNo)?.status === 'observed') {
      orderMutationFlowStore.clearActualStart(caseNo);
    }
    const request = ++sequence.current;
    setDraftDates({});
    setCheckedDates(undefined);
    setStaffOverrides({});
    setSubstituteStaffId('');
    setPhase('previewing'); setPreview(null); setError(null); setMissingAssignments(false);
    try {
      const data = await orderActualStartClient.preview(caseNo, { new_actual_start_date: date });
      const previewCaseNo = data.operation === 'date_only' ? data.case_no : data.actual_start.case_no;
      if (previewCaseNo !== caseNo || actualStartPreviewInputDate(data) !== date) throw new Error('實際開始日預覽識別資訊不一致。');
      if (!isActive(request, caseNo)) return;
      if (data.service_date_adjustment_reset || data.operation === 'reschedule') {
        setPreview(data);
        setPhase('idle');
        return;
      }
      if (!data.preview_fingerprint) {
        throw new Error('實際開始日預覽缺少指紋。');
      }
      await execute({
        payload: {
          operation: 'date_only',
          new_actual_start_date: data.after_actual_start_date,
          expected_order_version: data.order_version,
          preview_fingerprint: data.preview_fingerprint,
        },
        expectedActualStartDate: data.after_actual_start_date,
        idempotencyKey: `beta-actual-start-${crypto.randomUUID()}`,
      }, request, false);
    } catch (caught) {
      if (isActive(request, caseNo)) {
        const missingAssignments = (caught instanceof OrderMutationError || caught instanceof ApiHttpError)
          && caught.code === 'scheduling_assignments_required';
        setMissingAssignments(missingAssignments);
        setError(missingAssignments
          ? '目前缺少可接續的正式或歷史服務安排，本次未變更日期。請回服務日期入口輸入此次開始日並核對；歷史案件若仍缺少既定人員或排休資料，須先補齊該項資料。'
          : actualStartErrorMessage(caught, '無法讀取實際開始日的預覽，本次未儲存。請重新開啟案件再試；若仍失敗，請回報管理員。'));
        setPhase('idle');
      }
    }
  };

  const repreviewDraft = async (
    nextOverrides: Record<string, number>,
    nextSelectedDates?: string[],
    markChecked = false,
  ) => {
    if (!query || query.service_data_locked || busy || preview?.operation !== 'reschedule'
      || reset || actualStartPreviewInputDate(preview) !== date) return;
    const request = ++sequence.current;
    const hasOverrides = Object.keys(nextOverrides).length > 0;
    setPhase('previewing'); setError(null);
    try {
      const data = await orderActualStartClient.preview(caseNo, {
        new_actual_start_date: date,
        ...(nextSelectedDates ? { selected_service_dates: nextSelectedDates } : {}),
        ...(hasOverrides ? { date_staff_overrides: nextOverrides } : {}),
      });
      if (!isActive(request, caseNo)) return;
      if (data.operation !== 'reschedule' || data.actual_start.case_no !== caseNo
        || actualStartPreviewInputDate(data) !== date || data.service_date_adjustment_reset
        || (nextSelectedDates
          && data.scheduling.assignments.flatMap((assignment) => assignment.service_dates).join() !== nextSelectedDates.join())) {
        throw new Error('排班預覽與所選日期不一致，請重新預覽。');
      }
      setDraftDates({});
      if (markChecked && nextSelectedDates) setCheckedDates(nextSelectedDates);
      setStaffOverrides(nextOverrides);
      setSubstituteStaffId('');
      setPreview(data);
    } catch (caught) {
      if (isActive(request, caseNo)) setError(actualStartErrorMessage(caught, '無法讀取排班預覽，本次未儲存。請重新開啟案件再試。'));
    } finally {
      if (isActive(request, caseNo)) setPhase('idle');
    }
  };

  const reconcileStaffOverrides = (): Record<string, number> => {
    if (!hasStaffOverrides) return {};
    const nextOverrides: Record<string, number> = {};
    for (const assignment of assignments) {
      const currentDates = datesFor(assignment);
      const isOverriddenSegment = assignment.source_assignment_id === null
        || assignment.service_dates.some((day) => staffOverrides[day] === assignment.staff_id);
      for (const day of currentDates) {
        if (isOverriddenSegment) {
          nextOverrides[day] = assignment.staff_id;
        } else if (day in staffOverrides) {
          nextOverrides[day] = staffOverrides[day];
        }
      }
    }
    return nextOverrides;
  };

  const checkEditedSchedule = async () => {
    if (!edited || !validSelection) return;
    await repreviewDraft(reconcileStaffOverrides(), selectedDates, true);
  };

  const applySubstituteOverrides = async (staffId: number, datesToOverride: readonly string[]) => {
    if (!Number.isInteger(staffId) || staffId <= 0 || datesToOverride.length === 0) return;
    const isEditing = edited && validSelection;
    const nextOverrides: Record<string, number> = isEditing ? reconcileStaffOverrides() : { ...staffOverrides };
    const allowedDates = isEditing ? new Set(selectedDates) : null;
    for (const day of datesToOverride) {
      if (!allowedDates || allowedDates.has(day)) {
        nextOverrides[day] = staffId;
      }
    }
    const nextDates = isEditing ? selectedDates : checkedDates;
    await repreviewDraft(nextOverrides, nextDates, isEditing);
  };

  const clearSubstituteOverrides = async () => {
    const nextDates = edited && validSelection ? selectedDates : checkedDates;
    await repreviewDraft({}, nextDates, edited && validSelection);
  };

  const applyPreview = async () => {
    if (!query || query.service_data_locked || busy || preview?.operation !== 'reschedule'
      || edited || !canApply || !preview.preview_fingerprint || actualStartPreviewInputDate(preview) !== date) return;
    const request = ++sequence.current;
    await execute({
      payload: {
        operation: 'reschedule', new_actual_start_date: preview.actual_start.new_actual_start_date,
        ...(checkedDates && { selected_service_dates: checkedDates }),
        ...(hasStaffOverrides && { date_staff_overrides: staffOverrides }),
        expected_order_version: preview.order_version, expected_scheduling_version: preview.scheduling_version,
        preview_fingerprint: preview.preview_fingerprint, reason: reason.trim(),
      },
      expectedActualStartDate: preview.after_actual_start_date,
      idempotencyKey: `beta-actual-start-${crypto.randomUUID()}`,
    }, request, false);
  };

  const applyReset = async (candidate?: ActualStartPreview) => {
    if (inFlight.current.has(caseNo) || (candidate && (busy || query?.service_data_locked
      || actualStartPreviewInputDate(candidate) !== date))) return;
    const request = ++sequence.current;
    inFlight.current.add(caseNo);
    setPhase('applying'); setError(null);
    try {
      const { start } = await saveServiceDateReset(caseNo, candidate, reason.trim());
      if (!isActive(request, caseNo)) return;
      setQuery(start); setDate(start.current_actual_start_date ?? start.planned_start_date);
      setReason(''); setPreview(null); setPhase('observed');
      const applied = orderMutationFlowStore.getActualStart(caseNo);
      if (applied) onObserved?.(applied.command.payload.operation);
    } catch (caught) {
      if (!isActive(request, caseNo)) return;
      const state = orderMutationFlowStore.getActualStart(caseNo)?.status;
      setPhase(state === 'outcome_unknown' || state === 'observation_failed' ? state : 'idle');
      if (!state) setPreview(null);
      setError(actualStartErrorMessage(caught, '服務日期重排結果尚未確認。'));
    } finally {
      inFlight.current.delete(caseNo);
    }
  };

  const observe = async (command: ActualStartCommand, request: number) => {
    const observation = ++observationSequence.current;
    const saved = orderMutationFlowStore.getActualStart(caseNo);
    const receipt = saved?.receipt;
    if (!saved || !receipt || receipt.case_no !== caseNo || receipt.preview_fingerprint !== command.payload.preview_fingerprint) {
      throw new Error('實際開始日收據識別資訊不一致，已停止操作。');
    }
    orderMutationFlowStore.setActualStart(caseNo, { ...saved, status: 'observing', error: null });
    let data: ActualStart;
    try {
      data = await ordersQueryClient.getActualStart(caseNo);
    } catch (caught) {
      if (observation !== observationSequence.current) return;
      throw caught;
    }
    if (observation !== observationSequence.current) return;
    const schedulingNotObserved = receipt.operation === 'reschedule'
      && (data.scheduling_version === null || data.scheduling_version < receipt.scheduling_version);
    if (data.case_no !== caseNo || data.current_actual_start_date !== command.expectedActualStartDate
      || data.order_version < receipt.order_version || schedulingNotObserved) {
      throw new Error('實際開始日已回傳收據，但正式回讀尚未觀察到該版本與日期。');
    }
    orderMutationFlowStore.setActualStart(caseNo, { ...saved, status: 'observed', error: null });
    if (!isActive(request, caseNo)) return;
    setQuery(data); setDate(data.current_actual_start_date ?? data.planned_start_date); setReason('');
    setStaffOverrides({}); setSubstituteStaffId(''); setPreview(null); setPhase('observed');
    onBusyChange?.(false); onObserved?.(receipt.operation);
  };

  const execute = async (command: ActualStartCommand, request: number, recoveringUnknown: boolean) => {
    if (inFlight.current.has(caseNo)) return;
    inFlight.current.add(caseNo);
    setPhase('applying'); setError(null); onBusyChange?.(true);
    orderMutationFlowStore.setActualStart(caseNo, { status: 'applying', command, receipt: null, error: null });
    try {
      const receipt = await orderActualStartClient.apply(caseNo, command.payload, { idempotencyKey: command.idempotencyKey });
      orderMutationFlowStore.setActualStart(caseNo, { status: 'observation_failed', command, receipt, error: null });
    } catch (caught) {
      const rejected = isDefinitiveOrderMutationRejection(caught);
      const rolledBack = (caught instanceof ApiHttpError || caught instanceof OrderMutationError)
        && caught.code === 'actual_start_persistence_constraint_violation';
      if (rejected && (!recoveringUnknown || rolledBack)) {
        orderMutationFlowStore.clearActualStart(caseNo);
        if (isActive(request, caseNo)) {
          setPreview(null); setQuery(null); setPhase('idle'); onBusyChange?.(false);
          setError(`實際開始日未通過檢查，請重新讀取並預覽：${actualStartErrorMessage(caught, '實際開始日未儲存。')}`);
        }
      } else {
        const recovery = recoveringUnknown
          ? '實際開始日結果仍未確認；請恢復權限後以原操作重新確認。'
          : '實際開始日是否儲存尚未確認。請點「以原操作重新確認實際開始日」，不要另外送一筆。';
        const message = caught instanceof ApiDecodeError
          ? `${formatOrderMutationError(caught)}${recovery}`
          : recovery;
        orderMutationFlowStore.setActualStart(caseNo, { status: 'outcome_unknown', command, receipt: null, error: message });
        if (isActive(request, caseNo)) {
          setPhase('outcome_unknown');
          setError(message);
        }
      }
      inFlight.current.delete(caseNo);
      return;
    }
    try {
      await observe(command, request);
    } catch (caught) {
      const saved = orderMutationFlowStore.getActualStart(caseNo);
      if (saved?.status === 'observing' && saved.receipt) {
        orderMutationFlowStore.setActualStart(caseNo, { ...saved, status: 'observation_failed', error: caught instanceof Error ? caught.message : '實際開始日回讀失敗。' });
      }
      if (isActive(request, caseNo)) { setPhase('observation_failed'); setError(caught instanceof Error ? caught.message : '實際開始日回讀失敗。'); }
    } finally { inFlight.current.delete(caseNo); }
  };


  const retryApply = async () => {
    const existing = orderMutationFlowStore.getActualStart(caseNo);
    if (existing?.status !== 'outcome_unknown' || existing.command === null || existing.receipt) return;
    if (existing.command.payload.operation === 'date_only') {
      let data: ActualStart;
      try {
        data = await ordersQueryClient.getActualStart(caseNo);
      } catch (caught) {
        setError(`實際開始日結果仍未確認，請稍後重新讀取：${caught instanceof Error ? caught.message : '未知錯誤'}`);
        return;
      }
      if (data.current_actual_start_date === existing.command.payload.new_actual_start_date
        && data.order_version > existing.command.payload.expected_order_version) {
        orderMutationFlowStore.setActualStart(caseNo, { ...existing, status: 'observed', error: null });
        setQuery(data); setDate(data.current_actual_start_date); setReason(''); setPhase('observed'); setError(null);
        onBusyChange?.(false); onObserved?.('date_only');
        return;
      }
      if (data.order_version !== existing.command.payload.expected_order_version) {
        setError('實際開始日結果與原操作不同，請重新讀取後確認。');
        return;
      }
    }
    await execute(existing.command, sequence.current, true);
  };

  const retryObservation = async () => {
    const current = orderMutationFlowStore.getActualStart(caseNo);
    if (inFlight.current.has(caseNo) || current?.status !== 'observation_failed' || !current.receipt) return;
    inFlight.current.add(caseNo);
    const request = sequence.current;
    setPhase('applying'); setError(null);
    try { await observe(current.command, request); }
    catch (caught) {
      const saved = orderMutationFlowStore.getActualStart(caseNo);
      if (saved?.status === 'observing' && saved.receipt) {
        orderMutationFlowStore.setActualStart(caseNo, { ...saved, status: 'observation_failed', error: caught instanceof Error ? caught.message : '實際開始日回讀失敗。' });
      }
      if (isActive(request, caseNo)) { setPhase('observation_failed'); setError(caught instanceof Error ? caught.message : '實際開始日回讀失敗。'); }
    }
    finally { inFlight.current.delete(caseNo); }
  };
  const draftRef = useUnsavedDraft('實際開始日期', {
    '實際開始日期': date, '原因': reason,
    '服務日期': edited || hasStaffOverrides || (preview && checkedDates)
      ? `${selectedDates.join('、')}${hasStaffOverrides ? `|${Object.entries(staffOverrides).sort().map(([day, id]) => `${day}:${id}`).join(',')}` : ''}`
      : '',
  }, {
    enabled: !!query,
    baseline: { '實際開始日期': query?.current_actual_start_date ?? query?.planned_start_date ?? '', '原因': '', '服務日期': '' },
    busy: requestPending,
    save: query && !unresolved && !query.service_data_locked && !reset
      ? query.has_formal_assignments
        ? !edited && preview?.operation === 'reschedule' && canApply && actualStartPreviewInputDate(preview) === date ? applyPreview : undefined
        : confirm
      : undefined,
  });


  return (
    <section className="order-actual-start-panel" ref={draftRef} aria-label={`案件 ${caseNo} 實際開始日`}>
      <h4>確認／更正實際開始日</h4>
      <p>請輸入實際開始日。若變更會影響排班或合併／分裂結果，請先核對預覽再確認。</p>
      {(!autoLoad || error) && <button className="order-secondary-action" type="button" disabled={busy} onClick={() => void load()}>讀取實際開始日</button>}
      {phase === 'loading' && <p role="status">讀取實際開始日中…</p>}
      {query && (
        <>
          <p>目前實際開始：{query.current_actual_start_date ?? '尚未確認'}；計畫開始：{query.planned_start_date}</p>
          {query.service_data_locked && <p role="status">服務資料已鎖定，不可修改實際開始日。</p>}
          <><label>實際開始日期
            <input ref={saveFieldRef} aria-required="true" aria-label="更正實際開始日期" type="date" value={date} disabled={busy || query.service_data_locked}
              onChange={(event) => {
                sequence.current += 1;
                setDate(event.target.value);
                setPreview(null);
                setDraftDates({});
                setCheckedDates(undefined);
                setStaffOverrides({});
                setSubstituteStaffId('');
                setError(null);
                setMissingAssignments(false);
                setPhase('idle');
              }} />
          </label>{saveValidation.feedback}</>
          <label>原因（選填）<textarea maxLength={500} value={reason} disabled={busy || query.service_data_locked} onChange={event => setReason(event.target.value)} /></label>
          {!reset && <button className={preview ? "order-secondary-action" : "btn-primary-action"} type="button" disabled={busy || query.service_data_locked} onClick={() => void confirm()}>
            {query.has_formal_assignments ? '預覽日期與逐段排班' : '儲存實際開始日'}
          </button>}
        </>
      )}
      {preview && (
        <>
          <p>實際開始：{preview.before_actual_start_date ?? '未確認'} → {preview.after_actual_start_date}</p>
          {preview.accounting_freeze_reminder && <p role="status">{preview.accounting_freeze_reminder}</p>}
          {reset && <p>{resetServiceDateSummary(reset)}</p>}
          {reset && preview.operation === 'date_only' && <OrderReadOnlyServiceDateCalendar dates={reset.service_dates} dayHours={resetServiceDateHours(reset)} />}
          {preview.operation === 'date_only'
            ? !reset && <p>目前尚無排班；本次只保存日期，不建立排班、帳務、薪資或服務完成資料。</p>
            : <>
              <p>{reset ? '請核對各段服務日期。' : '點選日期可排班或取消班次。休息日及後續月份也可選取，請維持各段服務天數。'}</p>
              <div className="caregiver-schedule-blocks">
                {preview.scheduling.assignments.map((assignment) => (
                  <section className="caregiver-schedule-block" key={assignment.candidate_key}>
                    <header><h4>{staffNames[assignment.staff_id] ?? staffIdentity.label(assignment.staff_id)}</h4></header>
                    {reset ? <OrderReadOnlyServiceDateCalendar dates={assignment.service_dates} dayHours={resetServiceDateHours(reset)} /> :
                      <ActualStartScheduleCalendar
                        minimumDate={date} dates={datesFor(assignment)}
                        maximumDate={lastSelectableDate}
                        requiredDays={assignment.service_dates.length}
                        disabled={busy || Boolean(query?.service_data_locked)}
                        dayDetails={(day) => {
                          const conflict = conflicts.find(
                            (item) => item.date === day && item.staff_id === assignment.staff_id,
                          );
                          return conflict
                            ? { conflict: true, annotation: conflict.conflict_case_no ?? '不可排班' }
                            : {};
                        }}
                        onChange={(dates) => setDraftDates((current) => ({ ...current, [assignment.candidate_key]: dates }))}
                      />}
                  </section>
                ))}
              </div>
              {!reset && conflicts.length > 0 && (
                <div role="alert" className="actual-start-conflicts">
                  <p>草稿排班有 {conflicts.length} 筆檔期衝突，解決所有衝突後方可儲存：</p>
                  <ul>
                    {conflicts.map((conflict) => (
                      <li key={`${conflict.staff_id}-${conflict.date}-${conflict.conflict_type}`}>
                        {conflict.date}・{conflict.staff_name ?? staffNames[conflict.staff_id] ?? staffIdentity.label(conflict.staff_id)}：
                        {conflict.message ?? (conflict.conflict_case_no ? `與案件 ${conflict.conflict_case_no} 排班衝突` : '排班衝突')}
                      </li>
                    ))}
                  </ul>
                  {substituteOptions.length > 0 && (
                    <div className="actual-start-substitute-picker">
                      <label>
                        指派代班月嫂（{conflictDates[0]}{conflictDates.length > 1 ? `～${conflictDates.at(-1)}` : ''}，共 {conflictDates.length} 天）
                        <select
                          aria-label="選擇衝突日代班月嫂"
                          value={substituteStaffId}
                          disabled={busy || Boolean(query?.service_data_locked)}
                          onChange={(event) => setSubstituteStaffId(event.target.value)}
                        >
                          <option value="">請選擇代班月嫂</option>
                          {substituteOptions.map((option) => (
                            <option key={option.id} value={String(option.id)}>{option.label}</option>
                          ))}
                        </select>
                      </label>
                      <button
                        className="btn-primary-action"
                        type="button"
                        disabled={busy || !substituteStaffId || Boolean(query?.service_data_locked)}
                        onClick={() => void applySubstituteOverrides(Number(substituteStaffId), conflictDates)}
                      >
                        指派代班並重新預覽
                      </button>
                    </div>
                  )}
                </div>
              )}
              {!reset && hasStaffOverrides && (
                <p>
                  已指定代班日期（{Object.keys(staffOverrides).length} 天）。
                  <button className="order-secondary-action" type="button" disabled={busy || Boolean(query?.service_data_locked)} onClick={() => void clearSubstituteOverrides()}>
                    清除代班指派
                  </button>
                </p>
              )}
              {edited
                ? <p>預計結束日 {selectedDates.toSorted().at(-1) ?? '未選'}。{!validSelection && '請補足或減少各段天數，並依人員順序排班，每天只排一段。'}</p>
                : <p>正式結束：{preview.actual_end_date}；狀態：{preview.lifecycle_impact.before_status} → {preview.lifecycle_impact.after_status}</p>}
              {!reset && edited && <button className="btn-primary-action" type="button" disabled={busy || !validSelection || query?.service_data_locked}
                onClick={() => void checkEditedSchedule()}>重新預覽調整後的排班</button>}
              {!reset && <button className="btn-primary-action" type="button" disabled={busy || edited || !canApply || query?.service_data_locked}
                onClick={() => void applyPreview()}>確認調整開始日與排班</button>}
            </>}
          {reset && !unresolved && <button className="btn-primary-action" type="button" disabled={busy || query?.service_data_locked}
            onClick={() => void applyReset(preview)}>取消合併／分裂結果並重新排班</button>}
        </>
      )}
      {phase === 'previewing' && <p role="status">正在確認實際開始日…</p>}
      {(flowPhase === 'applying' || flowPhase === 'observing' || phase === 'applying') && <p role="status">實際開始日套用／回讀中…</p>}
      {flow?.command.resetPreview && (flowPhase === 'outcome_unknown' || flowPhase === 'observation_failed') &&
        <button className="order-secondary-action" type="button" onClick={() => void applyReset()}>讀取重排結果</button>}
      {!flow?.command.resetPreview && (flowPhase === 'outcome_unknown' || phase === 'outcome_unknown') && <button className="order-secondary-action" type="button" onClick={() => void retryApply()}>以原操作重新確認實際開始日</button>}
      {!flow?.command.resetPreview && (flowPhase === 'observation_failed' || phase === 'observation_failed') && <button className="order-secondary-action" type="button" onClick={() => void retryObservation()}>只重新讀取實際開始日結果</button>}
      {unresolved && !requestPending && onLeavePending && <>
        <p>原操作已保留於本次工作階段。可先返回待辦看板，再次開啟案件後繼續確認；確認前請勿重新整理或關閉分頁。</p>
        <button className="order-secondary-action" type="button" onClick={onLeavePending}>保留原操作並返回待辦看板</button>
      </>}
      {(flowPhase === 'observed' || phase === 'observed') && <p role="status">實際開始日已完成正式回讀{query?.current_actual_start_date ? `：${query.current_actual_start_date}` : '。'}</p>}
      {(flow?.error ?? error) && <p role="alert">{flow?.error ?? error}</p>}
      {missingAssignments && onOpenServiceDates && (
        <button className="btn-primary-action" type="button" onClick={onOpenServiceDates}>前往精算並確認服務日期</button>
      )}
    </section>
  );
};

function ActualStartScheduleCalendar({ minimumDate, maximumDate, dates, requiredDays, disabled, dayDetails, onChange }: {
  minimumDate: string;
  maximumDate: string;
  dates: string[];
  requiredDays: number;
  disabled: boolean;
  dayDetails?: (date: string) => { holidayName?: string | null; rest?: boolean; laterSegment?: boolean; conflict?: boolean; annotation?: string };
  onChange: (dates: string[]) => void;
}) {
  const [month, setMonth] = useState((dates[0] ?? minimumDate).slice(0, 7));
  const minMonth = minimumDate.slice(0, 7);
  const maxMonth = maximumDate.slice(0, 7);
  const activeMonth = month >= minMonth && month <= maxMonth ? month : (dates[0] ?? minimumDate).slice(0, 7);
  if (requiredDays === 0) return null;
  return <>
    <p>已排 {dates.length} 天，本段需排 {requiredDays} 天</p>
    <OrderServiceDateCalendar
      month={activeMonth} onMonthChange={setMonth} monthRange={[minMonth, maxMonth]}
      selectedDates={dates} dayDetails={dayDetails}
      isDateDisabled={(day) => disabled || day < minimumDate || day > maximumDate}
      onToggle={(day) => onChange(dates.includes(day) ? dates.filter((date) => date !== day) : [...dates, day].sort())}
    />
  </>;
}
