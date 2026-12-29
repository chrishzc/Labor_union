import './OrderActionPanels.css';
import { ServiceDateVersionComparison } from './ServiceDateVersionComparison';
import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { getAdminSessionScopeRevision, subscribeAdminSessionScope } from '../api/auth/session_client';
import { matchingPlanNeedsAttention, matchingPlanSyncNextStep, type MatchingPlanSync } from '../api/orders/matching_plan_sync_schemas';
import { orderTermsMutationClient, type OrderTermsQuery } from '../api/orders/order_terms_mutation_client';
import { ApiHttpError, OrderMutationError, formatOrderMutationError, isDefinitiveOrderMutationRejection } from '../api/orders/order_mutation_errors';

const period = (dates: readonly string[], confirmedDays = true) => dates.length
  ? `${dates[0]} ～ ${dates.at(-1)}${confirmedDays ? `（${dates.length} 個服務日）` : ''}`
  : '尚未確認完整服務日期';

interface Props {
  caseNo: string;
  orderVersion: number;
  sync?: MatchingPlanSync | null;
  applyResult?: MatchingPlanSync | null;
  disabled?: boolean;
  onRefreshed: (query: OrderTermsQuery, result: MatchingPlanSync) => void | Promise<void>;
  onOpenMatching: () => void;
  onOpenServiceDates?: () => void;
  onOpenIntake?: () => void;
  onOpenContracts?: () => void;
  onBusyChange?: (busy: boolean) => void;
}

type Operation = { result?: MatchingPlanSync; error?: string; busy: boolean; scope: string; readbackConfirmed?: boolean };
type PendingRequest = { scope: string; controller: AbortController };
const operationScope = (session: number, caseNo: string, orderVersion: number, sync?: MatchingPlanSync | null) =>
  JSON.stringify([session, caseNo, orderVersion, sync?.plan_id ?? null, sync?.plan_version ?? null]);

function isDefiniteRejection(error: unknown): boolean {
  if (!(error instanceof OrderMutationError || error instanceof ApiHttpError) || error.retryable) return false;
  return isDefinitiveOrderMutationRejection(error)
    || (error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429);
}

export function MatchingPlanSyncNotice({ caseNo, orderVersion, sync, applyResult, disabled, onRefreshed, onOpenMatching, onOpenServiceDates, onOpenIntake, onOpenContracts, onBusyChange }: Props) {
  const session = useSyncExternalStore(subscribeAdminSessionScope, getAdminSessionScopeRevision);
  const scope = operationScope(session, caseNo, orderVersion, sync);
  const [operation, setOperation] = useState<Operation>({scope, busy: false});
  const pending = useRef<PendingRequest | null>(null);
  const operationKey = useRef<{scope: string; key: string} | null>(null);
  const currentScope = useRef(scope);
  const onBusy = useRef(onBusyChange);
  currentScope.current = scope;
  onBusy.current = onBusyChange;
  useEffect(() => {
    setOperation(previous => previous.scope === scope ? previous : {scope, busy: false});
    return () => {
      if (operationKey.current?.scope === scope) operationKey.current = null;
      if (pending.current?.scope === scope) {
        pending.current.controller.abort();
        pending.current = null;
        onBusy.current?.(false);
      }
    };
  }, [scope]);

  const state = operation.scope === scope ? operation : {scope, busy: false};
  const response = state.result ?? applyResult;
  const canRetryKnownResult = state.readbackConfirmed && state.result?.status !== 'synced';
  const result = canRetryKnownResult && response?.status === 'unchanged' && matchingPlanNeedsAttention(sync) ? sync : response ?? sync;
  if (!result || (!matchingPlanNeedsAttention(result) && result.status !== 'synced' && !state.error && !result.accounting_freeze_reminder)) return null;
  const attention = matchingPlanNeedsAttention(result);
  // A definite non-writing result does not close the action when fresh facts still allow alignment.
  const canAlign = !sync?.requires_date_reconfirmation && sync?.status === 'stale' && sync.can_align
    && sync.plan_id !== null && sync.plan_version !== null && sync.matching_segment_id !== null
    && ((result.status === 'stale' && result.can_align && !result.requires_date_reconfirmation && !state.result)
      || canRetryKnownResult);
  const nextStep = matchingPlanSyncNextStep(result);
  const openNextStep = (nextStep.work === 'service' ? onOpenServiceDates
    : nextStep.work === 'intake' ? onOpenIntake
      : nextStep.work === 'contracts' ? onOpenContracts : onOpenMatching) ?? onOpenMatching;
  const execute = async (previous?: MatchingPlanSync) => {
    if (pending.current?.scope === scope || disabled || (!previous && (!canAlign || !sync || sync.plan_id === null || sync.plan_version === null))) return;
    const request = {scope, controller: new AbortController()};
    pending.current?.controller.abort();
    pending.current = request;
    const signal = request.controller.signal;
    const isCurrent = () => !signal.aborted && pending.current === request
      && scope === currentScope.current && session === getAdminSessionScopeRevision();
    let received = previous;
    setOperation({scope, busy: true, result: previous});
    onBusy.current?.(true);
    try {
      if (!received && sync?.plan_id !== null && sync?.plan_id !== undefined && sync.plan_version !== null) {
        const payload = {expected_order_version: orderVersion, expected_plan_id: sync.plan_id, expected_plan_version: sync.plan_version};
        if (operationKey.current?.scope !== scope) operationKey.current = {scope, key: crypto.randomUUID()};
        received = await orderTermsMutationClient.syncMatchingPlan(caseNo, payload, {idempotencyKey: operationKey.current.key, signal});
        if (!isCurrent()) return;
        // A decoded response is a known outcome; any later readback failure is query-only.
        operationKey.current = null;
        setOperation({scope, busy: true, result: received});
      }
      if (!received) throw new Error('媒合方案同步未回傳結果。');
      const refreshed = await orderTermsMutationClient.query(caseNo, {signal});
      if (!isCurrent()) return;
      if (refreshed.case_no !== caseNo || refreshed.order_version < orderVersion) throw new Error('案件回讀版本不符。');
      if (received.status === 'synced' && (!refreshed.matching_plan_sync
        || matchingPlanNeedsAttention(refreshed.matching_plan_sync)
        || refreshed.matching_plan_sync.plan_id !== received.plan_id
        || refreshed.matching_plan_sync.plan_version !== received.plan_version
        || refreshed.matching_plan_sync.matching_segment_id !== received.matching_segment_id)) {
        throw new Error('已同步，但尚未讀回相符的新媒合方案版本。');
      }
      const observedScope = operationScope(session, caseNo, refreshed.order_version, refreshed.matching_plan_sync);
      // The parent may adopt the observed version synchronously while handling this refresh.
      if (observedScope !== scope) setOperation({scope: observedScope, busy: false, result: received, readbackConfirmed: true});
      await onRefreshed(refreshed, received);
      if (isCurrent()) setOperation({scope: observedScope, busy: false, result: received, readbackConfirmed: true});
    } catch (error) {
      if (isCurrent()) {
        if (!received && isDefiniteRejection(error)) operationKey.current = null;
        setOperation({scope, busy:false, result:received, error:received
          ? '對齊結果已收到，但最新資料尚未確認，請重新讀取，不會再次送出。'
          : formatOrderMutationError(error) ?? (error instanceof Error ? error.message : '無法確認媒合方案對齊結果，請用同一筆操作重新確認。')});
      }
    } finally {
      if (pending.current === request) {
        pending.current = null;
        onBusy.current?.(false);
      }
    }
  };

  return <section className={attention ? 'matching-plan-sync-notice contract-signing-date-warning' : 'matching-plan-sync-notice order-v2-notice'}
    aria-label="媒合方案日期同步" role={attention ? 'alert' : 'status'}>
    {attention ? <>
      {result.requires_date_reconfirmation ? <strong>服務日期需要重新確認</strong> : <>
        <strong>{result.status === 'conflict' ? '月嫂檔期有衝突'
          : result.status === 'manual_required' ? '媒合方案需要人工處理' : '媒合方案區段與訂單預期服務日期不一致'}</strong>
        <p>訂單預期日期：{period(result.expected_service_dates)}</p>
        <p>媒合方案日期：{period(result.matching_service_dates, false)}</p>
      </>}
      {result.reason && <p>{result.reason}</p>}
      <p>{canAlign ? '目前媒合方案區段／檔期與訂單預期服務日期不一致，請先一鍵對齊後再核對或列印契約。' : nextStep.guidance}</p>
    </> : result.status === 'synced' && <strong>已同步更新媒合方案區段至 {period(result.expected_service_dates)}</strong>}
    {attention && onOpenServiceDates && nextStep.work !== 'contracts' && nextStep.work !== 'intake' && <ServiceDateVersionComparison caseNo={caseNo} orderVersion={orderVersion}
      sync={result} disabled={disabled || state.busy} onOpenServiceDates={onOpenServiceDates}
      onBusyChange={onBusyChange} onRefreshed={onRefreshed} />}
    {result.accounting_freeze_reminder && <p role="alert">{result.accounting_freeze_reminder}</p>}
    {state.error && <p role="alert">{state.error}</p>}
    <div className="order-case-action-row">
      {canAlign && <button className="btn-primary-action" type="button" disabled={disabled || state.busy} onClick={() => void execute()}>
        {state.busy ? '正在對齊媒合方案…' : '一鍵對齊媒合方案區段'}</button>}
      {state.error && state.result && <button className="order-secondary-action" type="button" disabled={disabled || state.busy} onClick={() => void execute(state.result)}>重新讀取媒合方案</button>}
      {attention && <button className={canAlign || result.requires_date_reconfirmation ? "order-secondary-action" : "btn-primary-action"} type="button" disabled={disabled || state.busy} onClick={openNextStep}>{nextStep.label}</button>}
    </div>
  </section>;
}
