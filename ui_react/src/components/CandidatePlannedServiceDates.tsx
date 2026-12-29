import { useUnsavedDraft } from './UnsavedChanges';
import { useEffect, useRef, useState } from 'react';
import { ordersQueryClient } from '../api/orders/order_query_client';
import type { OrderTerms, OrderCalendarDetail } from '../api/orders/order_query_schemas';
import { ordersMutationClient } from '../api/orders/order_mutation_client';
import type { ServiceDateConfirmationQueryView } from '../api/orders/order_mutation_schemas';
import { candidateContactPoolClient, type CandidateWeeklyServicePreview, type CaseWeeklyServicePreview } from '../api/scheduling/candidate_contact_pool_client';
import { schedulePrecisionClient, type SchedulePrecisionResult } from '../api/scheduling/schedule_precision_client';
import { applyServiceDatesFlow, previewServiceDatesFlow, selectServiceDates, updateServiceDatesReason, retryServiceDatesApplyFlow, retryServiceDatesObservationFlow } from '../adapters/orders/order_mutation_adapter';
import { orderMutationFlowStore } from '../adapters/orders/order_mutation_flow_store';

const WEEKDAYS = ['星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日'];
const PENDING = new Set(['outcome_unknown', 'observation_failed', 'apply_pending', 'receipt_received', 'requery_loading']);
const sameDates = (a: string[], b: string[]) => a.length === b.length && a.every((value, index) => value === b[index]);
const message = (error: unknown) => error instanceof Error ? error.message : '預計日期操作失敗，請重新讀取。';

/** Restore visible weekday selections from the saved dates, without changing the dates. */
export function inferRestWeekdays(savedDates: string[]): number[] | null {
  if (!savedDates.length) return null;
  let minDate = Infinity;
  let maxDate = -Infinity;
  const workedWeekdays = new Set<number>();
  for (const value of savedDates) {
    const date = new Date(`${value}T00:00:00Z`);
    const timestamp = date.getTime();
    if (!Number.isFinite(timestamp) || date.toISOString().slice(0, 10) !== value) return null;
    minDate = Math.min(minDate, timestamp);
    maxDate = Math.max(maxDate, timestamp);
    workedWeekdays.add((date.getUTCDay() + 6) % 7);
  }
  const seenWeekdays = new Set<number>();
  for (let day = minDate; day <= maxDate && seenWeekdays.size < 7; day += 86_400_000) {
    seenWeekdays.add((new Date(day).getUTCDay() + 6) % 7);
  }
  if (seenWeekdays.size < 7) return null;
  return [...seenWeekdays].filter(day => !workedWeekdays.has(day)).sort((a, b) => a - b);
}

/** Only dates enter the existing Orders writer; weekday choices stay in this view. */
export function CandidatePlannedServiceDates({ caseNo, candidateId, startDate, onPreview, onSharedPreview, onEditStateChange, onSaved }: {
  caseNo: string; candidateId?: number; startDate: string;
  onPreview?: (preview: CandidateWeeklyServicePreview | null) => void;
  onSharedPreview?: (preview: CaseWeeklyServicePreview | null) => void;
  onEditStateChange?: (state: { dirty: boolean; busy: boolean }) => void;
  onSaved?: () => void;
}) {
  const [facts, setFacts] = useState<{ terms: OrderTerms; mode: OrderCalendarDetail; dates: ServiceDateConfirmationQueryView } | null>(null);
  const [weekdays, setWeekdays] = useState<number[] | null>(null);
  const [restingHolidays, setRestingHolidays] = useState<string[]>([]);
  const [holidays, setHolidays] = useState<SchedulePrecisionResult['national_holidays_found']>([]);
  const [dates, setDates] = useState<string[]>([]);
  const [busy, setBusy] = useState<'load' | 'calculate' | 'save' | null>('load');
  const [error, setError] = useState<string | null>(null);
  const [holidayReadFailed, setHolidayReadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [, refreshRecovery] = useState(0);
  const sequence = useRef(0);
  const saving = useRef(false);
  const identity = `${caseNo}:${candidateId}`;
  const currentIdentity = useRef(identity);
  currentIdentity.current = identity;
  const draft = orderMutationFlowStore.getServiceDatesDraft(caseNo);
  const unresolved = draft !== undefined && PENDING.has(draft.status);
  // The existing terms projection supplies assignment official_service_dates as service_dates; never use these as planned dates.
  const formalServiceDates = Array.from(new Set(facts?.terms.assignments?.flatMap(assignment => assignment.service_dates ?? []) ?? [])).sort();
  // A scheduling generation can exist before any staff assignment or official dates.
  const formal = (facts?.terms.assignments?.length ?? 0) > 0 || formalServiceDates.length > 0;
  const unsaved = facts !== null && dates.length > 0 && !sameDates(dates, facts.dates.current_dates);
  useEffect(() => { onEditStateChange?.({ dirty: unsaved, busy: busy !== null || unresolved }); }, [unsaved, busy, unresolved, onEditStateChange]);
  useEffect(() => () => onEditStateChange?.({ dirty: false, busy: false }), [onEditStateChange]);
  const emitPreview = (preview: CandidateWeeklyServicePreview | CaseWeeklyServicePreview | null) => {
    if (candidateId === undefined) onSharedPreview?.(preview);
    else onPreview?.(preview as CandidateWeeklyServicePreview | null);
  };
  const loadWeekly = (options?: { signal?: AbortSignal; serviceDates?: string[] }) => candidateId === undefined
    ? candidateContactPoolClient.previewCaseWeeklyService(caseNo, options)
    : candidateContactPoolClient.previewWeeklyService(caseNo, candidateId, options);

  useEffect(() => {
    currentIdentity.current = identity;
    const controller = new AbortController();
    sequence.current += 1;
    setFacts(null); setWeekdays(null); setRestingHolidays([]); setHolidays([]); setDates([]); setError(null); setHolidayReadFailed(false); setBusy('load'); emitPreview(null);
    const unsubscribe = orderMutationFlowStore.subscribe(() => refreshRecovery(value => value + 1));
    void Promise.all([
      ordersQueryClient.getOrderTerms(caseNo, { signal: controller.signal }),
      ordersQueryClient.getOrderCalendarDetail(caseNo, { signal: controller.signal }),
      ordersMutationClient.getServiceDates(caseNo, { signal: controller.signal }),
      loadWeekly({ signal: controller.signal }),
    ]).then(async ([terms, mode, saved, preview]) => {
      if (controller.signal.aborted) return;
      if ([terms.case_no, mode.case_no, saved.case_no].some(value => value !== caseNo)
        || terms.order_version !== saved.order_version || terms.scheduling_version !== saved.scheduling_version) {
        throw new Error('案件資料版本不同，請重新開啟每週服務時間說明。');
      }
      const inferred = inferRestWeekdays(saved.current_dates);
      setFacts({ terms, mode, dates: saved }); setDates(saved.current_dates); setWeekdays(inferred); emitPreview(preview);
      if (!saved.current_dates.length || terms.assignments?.length) return;
      const ordered = [...saved.current_dates].sort();
      const plannedStart = terms.terms.planned_start_date ?? startDate;
      const first = plannedStart <= ordered[0] && saved.selectable_dates.includes(plannedStart) ? plannedStart : ordered[0];
      const last = ordered[ordered.length - 1];
      const calendarDays = (Date.parse(last) - Date.parse(first)) / 86_400_000 + 1;
      // Query a continuous calendar span so every saved-period holiday is returned.
      // A workday calculation could stop early if previously resting holidays are counted as work.
      // Ignore its proposed dates; the confirmed dates remain authoritative.
      try {
        const result = await schedulePrecisionClient.calculate({
          case_no: caseNo, actual_start_date: first, target_service_days: calendarDays,
          service_mode: mode.original_service_type ?? mode.service_mode ?? '人工排休',
          custom_rest_weekdays: [], custom_holiday_rest_dates: [],
        }, { signal: controller.signal });
        if (controller.signal.aborted) return;
        const worked = new Set(saved.current_dates);
        const discovered = result.national_holidays_found.filter(day => day.date >= first && day.date <= last)
          .map(day => ({ ...day, is_worked: worked.has(day.date) }));
        setHolidays(discovered);
        setRestingHolidays(discovered.filter(day => !day.is_worked
          && !inferred?.includes((new Date(`${day.date}T00:00:00Z`).getUTCDay() + 6) % 7)).map(day => day.date));
      } catch (reason) {
        if (!controller.signal.aborted) {
          setHolidayReadFailed(true);
          setError(`無法讀取已保存期間的國定假日：${message(reason)}。請重新讀取後再修改預計日期。`);
        }
      }
    }).catch(reason => { if (!controller.signal.aborted) setError(message(reason)); })
      .finally(() => { if (!controller.signal.aborted) setBusy(null); });
    return () => { controller.abort(); currentIdentity.current = ''; sequence.current += 1; unsubscribe(); };
  }, [caseNo, candidateId, onPreview, onSharedPreview, identity, startDate, loadAttempt]);

  const recalculate = async (next: number[], nextRestingHolidays = restingHolidays) => {
    if (!facts || saving.current || unresolved || formal || busy === 'load' || holidayReadFailed) return;
    const request = ++sequence.current;
    const active = () => currentIdentity.current === identity && sequence.current === request;
    setWeekdays(next); setRestingHolidays(nextRestingHolidays); setDates([]); setError(null); emitPreview(null);
    if (next.length === 7) { setBusy(null); setError('請至少保留一天可服務的星期。'); return; }
    setBusy('calculate');
    try {
      const result = await schedulePrecisionClient.calculate({
        case_no: caseNo, actual_start_date: startDate,
        target_service_days: facts.dates.contracted_service_days,
        service_mode: facts.mode.original_service_type ?? facts.mode.service_mode ?? '人工排休',
        custom_rest_weekdays: next,
        // Only this candidate editor defaults national holidays to work.
        // Other callers that omit this field retain the calculator's original policy.
        custom_holiday_rest_dates: nextRestingHolidays,
      });
      if (!active()) return;
      const proposed = result.day_by_day.filter(day => day.is_work_day).map(day => day.date);
      if (result.actual_start_date !== startDate || result.target_service_days !== facts.dates.contracted_service_days
        || proposed.length !== facts.dates.contracted_service_days
        || proposed.some(value => !facts.dates.selectable_dates.includes(value))) {
        throw new Error('試算日期與案件天數或可選範圍不同，尚未保存。');
      }
      const preview = await loadWeekly({ serviceDates: proposed });
      if (!active()) return;
      setHolidays(result.national_holidays_found); setDates(proposed); emitPreview(preview);
    } catch (reason) { if (active()) setError(message(reason)); }
    finally { if (active()) setBusy(null); }
  };

  const save = async (recovery?: 'apply' | 'observe') => {
    if (!facts || saving.current || formal || (!recovery && (busy || unresolved || dates.length === 0))) return;
    saving.current = true; setBusy('save'); setError(null);
    const intended = recovery ? [...(draft?.receiptView?.service_dates ?? draft?.selectedDates ?? [])] : [...dates];
    try {
      if (recovery === 'apply') await retryServiceDatesApplyFlow(caseNo);
      else if (recovery === 'observe') await retryServiceDatesObservationFlow(caseNo);
      else {
        const fresh = await ordersMutationClient.getServiceDates(caseNo);
        if (currentIdentity.current !== identity) return;
        if (fresh.order_version !== facts.dates.order_version || fresh.scheduling_version !== facts.dates.scheduling_version
          || fresh.current_version !== facts.dates.current_version) throw new Error('案件日期已被更新，請重新開啟後再保存。');
        orderMutationFlowStore.resetServiceDatesDraft(caseNo);
        orderMutationFlowStore.setServiceDatesQueryReady(caseNo, fresh);
        selectServiceDates(caseNo, intended); updateServiceDatesReason(caseNo, '保存每週服務時間說明的預計日期');
        const preview = await previewServiceDatesFlow(caseNo);
        if (currentIdentity.current !== identity) return;
        if (preview.order_version !== fresh.order_version || preview.scheduling_version !== fresh.scheduling_version
          || preview.current_version !== fresh.current_version || !sameDates(preview.service_dates, intended)) {
          throw new Error('預計日期版本已變更，請重新開啟後再保存。');
        }
        await applyServiceDatesFlow(caseNo);
      }
      const observed = orderMutationFlowStore.getServiceDatesDraft(caseNo);
      const saved = observed?.queryView;
      if (!saved || saved.current_version !== observed.receiptView?.confirmed_version || !sameDates(saved.current_dates, intended)) {
        throw new Error('保存回讀與這次日期不同，請至服務安排讀取目前結果。');
      }
      if (currentIdentity.current !== identity) return;
      setFacts({ ...facts, dates: saved }); setDates(saved.current_dates); setWeekdays(inferRestWeekdays(saved.current_dates));
      onSaved?.();
      const preview = await loadWeekly();
      if (currentIdentity.current === identity) emitPreview(preview);
    } catch (reason) { if (currentIdentity.current === identity) setError(message(reason)); }
    finally { saving.current = false; if (currentIdentity.current === identity) setBusy(null); }
  };
  useUnsavedDraft('人選預計服務日期', { '服務日期': dates }, { enabled: !!facts, baseline: { '服務日期': facts?.dates.current_dates ?? [] }, busy: busy !== null || unresolved });


  return <section aria-label="預計服務日期設定">
    {facts && !formal && <p>如果是連續服務，請直接點擊「無固定週休」。</p>}
    <p>原始匯入服務方式：<strong aria-label="原始匯入服務方式">{facts?.mode.original_service_type ?? facts?.mode.service_mode ?? '尚未提供'}</strong></p>
    <fieldset disabled={!facts || busy === 'save' || busy === 'load' || unresolved || formal || holidayReadFailed} aria-label="人工選定休假星期">
      <legend>人工選定休假星期</legend>
      {WEEKDAYS.map((label, value) => <label key={value}><input type="checkbox" checked={weekdays?.includes(value) ?? false}
        onChange={event => void recalculate(event.target.checked ? [...(weekdays ?? []), value].sort() : (weekdays ?? []).filter(day => day !== value))} />{label}</label>)}
      <button type="button" onClick={() => void recalculate([])}>無固定週休</button>
    </fieldset>
    {holidays.length > 0 && <fieldset disabled={weekdays === null || !facts || busy === 'save' || busy === 'load' || unresolved || formal || holidayReadFailed} aria-label="國定假日出勤設定" className="candidate-holiday-settings">
      <legend>國定假日</legend>
      {weekdays === null && <p>已依保存日期顯示國定假日出勤。固定週休未能推算，請先選定休假星期；原本未服務的國定假日會先保留休假。</p>}
      {holidays.map(day => {
        const rest = restingHolidays.includes(day.date);
        const name = day.name ?? '國定假日';
        const weekday = WEEKDAYS[(new Date(`${day.date}T00:00:00Z`).getUTCDay() + 6) % 7].slice(-1);
        return <div className="candidate-holiday-day" key={day.date}>
          <div><strong>{day.date}（{weekday}） {name}</strong>{!rest && !day.is_worked && <span>（依固定週休仍放假）</span>}</div>
          <div className="candidate-holiday-choices" role="radiogroup" aria-label={`${day.date} ${name}出勤`}>
            <label><input type="radio" name={`holiday-${identity}-${day.date}`} checked={!rest}
              onChange={() => weekdays !== null && void recalculate(weekdays, restingHolidays.filter(value => value !== day.date))} /><span>上班</span></label>
            <label><input type="radio" name={`holiday-${identity}-${day.date}`} checked={rest}
              onChange={() => weekdays !== null && void recalculate(weekdays, [...restingHolidays, day.date])} /><span>休假</span></label>
          </div>
        </div>;
      })}
      <p>個別選擇國定假日是否服務。固定週休仍依上方設定。</p>
    </fieldset>}
    {busy === 'load' && <p role="status">正在讀取預計日期…</p>}
    {formal && <p role="status">目前已有正式安排，這裡的預計日期不能修改。請到「服務安排」查看現行服務日期；尚未服務且需要更換已安排的月嫂，請使用「服務前更換月嫂」並確認預覽影響；服務中請核對「多月嫂排班」。若正式安排與月嫂資料不一致，請先核對案件資料，不要重新加入候選月嫂。</p>}
    {formal && formalServiceDates.length > 0 && <section aria-label="正式服務日期（唯讀）">
      <h4>已讀到的正式服務日期（唯讀）</h4>
      <p>共 {formalServiceDates.length} 個日期：{formalServiceDates.join('、')}</p>
    </section>}
    {formal && (formalServiceDates.length === 0 || facts?.terms.assignments?.some(assignment => !assignment.service_dates?.length)) &&
      <p role="status">尚未讀到完整的正式班表日期，請到「服務安排」核對。</p>}
    {busy === 'calculate' && <p role="status">正在重算每週服務時間…</p>}
    {error && <p role="alert">{error}</p>}
    {holidayReadFailed && <button type="button" onClick={() => setLoadAttempt(value => value + 1)}>重新讀取國定假日</button>}
    {unresolved && <p role="status">保存結果尚未完成回讀，請先接續原操作。</p>}
    {draft?.status === 'outcome_unknown' && <button type="button" disabled={busy !== null} onClick={() => void save('apply')}>接續保存預計日期</button>}
    {draft?.status === 'observation_failed' && <button type="button" disabled={busy !== null} onClick={() => void save('observe')}>重新取得保存結果</button>}
    {facts && dates.length > 0 && sameDates(dates, facts.dates.current_dates) && <p role="status">已保存預計日期：共 {dates.length} 天</p>}
    <button type="button" className="candidate-save-planned-dates" disabled={!facts || busy !== null || unresolved || formal || !dates.length || sameDates(dates, facts.dates.current_dates)} onClick={() => void save()}>保存預計日期</button>
  </section>;
}
