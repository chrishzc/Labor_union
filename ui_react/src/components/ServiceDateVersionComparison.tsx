import { useUnsavedNavigation } from './UnsavedChanges';
import { useEffect, useRef, useState } from 'react';
import type { MatchingPlanSync } from '../api/orders/matching_plan_sync_schemas';
import { matchingPlanNeedsAttention, matchingPlanSyncResultText } from '../api/orders/matching_plan_sync_schemas';
import { ordersMutationClient } from '../api/orders/order_mutation_client';
import type { ServiceDateConfirmationQueryView } from '../api/orders/order_mutation_schemas';
import { orderTermsMutationClient, type OrderTermsQuery } from '../api/orders/order_terms_mutation_client';
import { formatOrderMutationError } from '../api/orders/order_mutation_errors';
import { orderMutationFlowStore } from '../adapters/orders/order_mutation_flow_store';
import { applyServiceDatesFlow, previewServiceDatesFlow, selectServiceDates, updateServiceDatesReason } from '../adapters/orders/order_mutation_adapter';

const ordered = (dates: readonly string[]) => [...new Set(dates)].sort();
const sameDates = (left: readonly string[], right: readonly string[]) =>
  left.length === right.length && ordered(left).join(',') === ordered(right).join(',');
const summary = (dates: string[]) => `${dates[0]} ～ ${dates.at(-1)}｜共 ${dates.length} 天`;
const sameBasis = (left: ServiceDateConfirmationQueryView, right: ServiceDateConfirmationQueryView) =>
  left.case_no === right.case_no && left.order_version === right.order_version
  && left.scheduling_version === right.scheduling_version && left.current_version === right.current_version
  && sameDates(left.current_dates, right.current_dates);
const draftAvailable = (caseNo: string) => {
  const draft = orderMutationFlowStore.getServiceDatesDraft(caseNo);
  const start = orderMutationFlowStore.getActualStart(caseNo);
  if (start && start.status !== 'observed') return false;
  if (!draft) return true;
  return (draft.status === 'observed' || draft.status === 'idle' || draft.status === 'query_ready')
    && !draft.calculation && !draft.previewView && !draft.outcomeUnknown
    && (!draft.reason.trim() || draft.status === 'observed')
    && (!draft.queryView || sameDates(draft.selectedDates, draft.queryView.current_dates));
};
const validSelection = (query: ServiceDateConfirmationQueryView, dates: string[]) =>
  dates.length > 0 && dates.length === query.contracted_service_days
  && dates.every(date => query.selectable_dates.includes(date));

interface Props {
  caseNo: string;
  orderVersion: number;
  sync: MatchingPlanSync;
  disabled?: boolean;
  onOpenServiceDates: () => void;
  onBusyChange?: (busy: boolean) => void;
  onRefreshed: (query: OrderTermsQuery, result: MatchingPlanSync) => void | Promise<void>;
}

export function ServiceDateVersionComparison({ caseNo, orderVersion, sync, disabled, onOpenServiceDates, onBusyChange, onRefreshed }: Props) {
  const [loaded, setLoaded] = useState<{ scope: string; query: ServiceDateConfirmationQueryView } | null>(null);
  const { hasPendingChanges } = useUnsavedNavigation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [readbackPending, setReadbackPending] = useState(false);
  const intendedDates = useRef<string[] | null>(null);
  const [, refreshDraft] = useState(0);
  const active = useRef(false);
  const mounted = useRef(true);
  const scope = JSON.stringify([caseNo, orderVersion, sync]);
  const renderScope = useRef(scope);
  renderScope.current = scope;
  const onBusy = useRef(onBusyChange);
  onBusy.current = onBusyChange;
  useEffect(() => {
    mounted.current = true;
    const unsubscribe = orderMutationFlowStore.subscribe(() => refreshDraft(value => value + 1));
    return () => { mounted.current = false; unsubscribe(); onBusy.current?.(false); };
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setLoaded(null); setError(''); setReadbackPending(false);
    if (matchingPlanNeedsAttention(sync) && sync.expected_service_dates.length > 0) {
      void Promise.resolve().then(() => ordersMutationClient.getServiceDates(caseNo, { signal: controller.signal }))
        .then(result => {
          if (!controller.signal.aborted && renderScope.current === scope && result?.case_no === caseNo
            && result.order_version === orderVersion && result.current_version !== null) setLoaded({scope, query:result});
        }).catch(() => { /* The existing matching warning remains available if dates cannot be compared. */ });
    }
    return () => controller.abort();
  }, [scope]); // Scope includes the full suggested date list and every plan/version field.

  const query = loaded?.scope === scope ? loaded.query : null;
  const retained = ordered(query?.current_dates ?? []);
  const suggested = ordered(sync.expected_service_dates);
  const hasDifference = retained.length > 0 && suggested.length > 0 && !sameDates(retained, suggested);
  const canConfirm = !!sync.requires_date_reconfirmation && !!query && hasDifference;
  const available = !hasPendingChanges && draftAvailable(caseNo);
  const current = () => mounted.current && renderScope.current === scope;
  const refreshTerms = async () => {
    const observed = orderMutationFlowStore.getServiceDatesDraft(caseNo);
    if (observed?.status !== 'observed' || !observed.receiptView || !observed.queryView
      || observed.queryView.current_version !== observed.receiptView.confirmed_version
      || !intendedDates.current || !sameDates(observed.receiptView.service_dates, intendedDates.current)) {
      throw new Error('尚未讀回本次服務日期結果。');
    }
    const terms = await orderTermsMutationClient.query(caseNo);
    if (!current()) return;
    const received = observed.receiptView.matching_plan_sync;
    const confirmed = terms.matching_plan_sync;
    if (terms.case_no !== caseNo || terms.order_version < observed.receiptView.order_version
      || terms.scheduling_version < observed.receiptView.scheduling_version || !confirmed) {
      throw new Error('案件資料尚未讀回相符版本。');
    }
    if (received?.status === 'synced' && (matchingPlanNeedsAttention(confirmed)
      || confirmed.plan_id !== received.plan_id || confirmed.plan_version !== received.plan_version
      || confirmed.matching_segment_id !== received.matching_segment_id)) {
      throw new Error('已收到媒合同步收據，但尚未讀回相符的新版本。');
    }
    const freezeReminder = observed.receiptView.accounting_freeze_reminder
      ?? received?.accounting_freeze_reminder ?? confirmed.accounting_freeze_reminder;
    const applied = received ?? confirmed;
    await onRefreshed(terms, freezeReminder ? { ...applied, accounting_freeze_reminder: freezeReminder } : applied);
    if (current()) {
      setReadbackPending(false);
      setError(matchingPlanSyncResultText(confirmed) + (freezeReminder ?? ''));
    }
  };
  const execute = async (dates: string[]) => {
    if (!canConfirm || !query || disabled || active.current || !available
      || !validSelection(query, dates)) return;
    active.current = true; setBusy(true); setError(''); onBusy.current?.(true);
    intendedDates.current = dates;
    let ownKey: string | undefined;
    let previewCompleted = false;
    try {
      const [fresh, terms] = await Promise.all([
        ordersMutationClient.getServiceDates(caseNo),
        orderTermsMutationClient.query(caseNo),
      ]);
      if (!current()) return;
      if (!sameBasis(query, fresh) || terms.case_no !== caseNo || terms.order_version !== orderVersion
        || terms.scheduling_version !== fresh.scheduling_version
        || !terms.matching_plan_sync?.requires_date_reconfirmation
        || terms.matching_plan_sync.plan_id !== sync.plan_id
        || terms.matching_plan_sync.plan_version !== sync.plan_version
        || !sameDates(terms.matching_plan_sync.expected_service_dates, suggested)
        || !validSelection(fresh, dates) || !draftAvailable(caseNo)) {
        throw new Error('案件版本或服務日期草稿已變更，請重新讀取後再確認。');
      }
      orderMutationFlowStore.resetServiceDatesDraft(caseNo);
      orderMutationFlowStore.setServiceDatesQueryReady(caseNo, fresh);
      selectServiceDates(caseNo, dates);
      updateServiceDatesReason(caseNo, '依最新服務條件重新確認服務日期');
      ownKey = orderMutationFlowStore.getServiceDatesDraft(caseNo)?.idempotencyKey;
      const preview = await previewServiceDatesFlow(caseNo);
      if (!current()) return;
      if (preview.case_no !== caseNo || preview.order_version !== fresh.order_version
        || preview.scheduling_version !== fresh.scheduling_version || preview.current_version !== fresh.current_version
        || !sameDates(preview.service_dates, dates)) {
        throw new Error('日期預覽版本不符，尚未送出變更，請重新讀取。');
      }
      previewCompleted = true;
      await applyServiceDatesFlow(caseNo);
      if (!current()) return;
      setReadbackPending(true);
      const observed = orderMutationFlowStore.getServiceDatesDraft(caseNo);
      if (observed?.status !== 'observed' || !sameDates(observed.queryView?.current_dates ?? [], dates)) {
        throw new Error('尚未讀回所選服務日期；請至自訂日期確認讀取本次結果。');
      }
      await refreshTerms();
    } catch (caught) {
      if (current()) setError(formatOrderMutationError(caught) ?? (caught instanceof Error ? caught.message : '服務日期尚未確認，請讀取結果。'));
    } finally {
      // No apply was issued: only discard our own temporary preview, not another editor's draft.
      if (!previewCompleted && ownKey && orderMutationFlowStore.getServiceDatesDraft(caseNo)?.idempotencyKey === ownKey) {
        orderMutationFlowStore.resetServiceDatesDraft(caseNo);
      }
      active.current = false;
      if (mounted.current) { setBusy(false); onBusy.current?.(false); }
    }
  };
  const retryReadback = async () => {
    if (active.current || disabled) return;
    active.current = true; setBusy(true); setError(''); onBusy.current?.(true);
    try { await refreshTerms(); }
    catch (caught) { if (current()) setError(caught instanceof Error ? caught.message : '案件資料尚未讀回。'); }
    finally { active.current = false; if (mounted.current) { setBusy(false); onBusy.current?.(false); } }
  };

  if (!hasDifference) return sync.requires_date_reconfirmation && <p>請先確認服務日期，再同步媒合方案。<button type="button" className="order-secondary-action" disabled={disabled || busy} onClick={onOpenServiceDates}>自訂日期確認</button></p>;
  const added = suggested.filter(date => !retained.includes(date));
  const removed = retained.filter(date => !suggested.includes(date));
  return <div className="service-date-version-comparison" aria-label="服務日期版本比對與選擇更新">
    <div className="service-date-version-pair">
      <div><strong>目前保留版本（舊確認版）</strong><p>{summary(retained)}</p></div>
      <div><strong>依最新條件重算（新建議版）</strong><p>{summary(suggested)}</p></div>
    </div>
    <p><strong>新增上班：</strong>{added.join('、') || '無'}</p>
    <p><strong>新增休假：</strong>{removed.join('、') || '無'}</p>
    <p>若原有人工選定的休假（含國定假日）出現在新增上班清單，套用新版本將改為上班；可先到日曆微調。</p>
    {error && <p role="alert">{error}</p>}
    {canConfirm && !available && !busy && !readbackPending && <p>已有服務日期草稿或未完成的操作，請至自訂日期確認接續，不會覆寫原草稿。</p>}
    {canConfirm && validSelection(query!, retained) && <p>沿用目前確認版會保留原日期並重新確認版本，不會替換上班或休假日。</p>}
    {canConfirm && !validSelection(query!, retained) && <p>目前確認版不符合新天數或可選範圍，請至日曆調整。</p>}
    {canConfirm && !validSelection(query!, suggested) && <p>新建議日期超出可選範圍或天數不同，請先在日曆核對。</p>}
    <div className="order-case-action-row">
      {canConfirm && !readbackPending && <>
        <button type="button" className="order-secondary-action" disabled={disabled || busy || !available || !validSelection(query!, retained)} onClick={() => void execute(retained)}>沿用目前確認版（不更新）</button>
        <button type="button" className="btn-primary-action" disabled={disabled || busy || !available || !validSelection(query!, suggested)} onClick={() => void execute(suggested)}>套用新版本並同步媒合方案</button>
      </>}
      {readbackPending && <button type="button" className="order-secondary-action" disabled={disabled || busy} onClick={() => void retryReadback()}>重新讀取確認結果</button>}
      <button type="button" className="order-secondary-action" disabled={disabled || busy} onClick={onOpenServiceDates}>自訂日期確認</button>
    </div>
  </div>;
}
