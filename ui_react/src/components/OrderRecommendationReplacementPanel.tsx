import { taipeiDate } from '../shared/taipeiTime';
import { useUnsavedDraft } from './UnsavedChanges';
import { compareStaffUnionNumbers } from '../adapters/staff/staff_directory_adapter';
import { useStaffIdentityLabels } from './StaffIdentityProvider';
import { loadActiveStaffIds } from '../api/staff_directory/staff_directory_client';
import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { ordersQueryClient } from '../api/orders/order_query_client';
import { candidateContactPoolClient, type CandidateContactPool } from '../api/scheduling/candidate_contact_pool_client';
import { waitingDepositLockClient, type ActiveWaitingDepositPlan } from '../api/scheduling/waiting_deposit_lock_client';
import { matchingPlanCommunicationClient, type FormalPlanContactState } from '../api/scheduling/matching_plan_communication_client';
import { matchingCandidateWorkflowClient } from '../api/scheduling/matching_candidate_workflow_client';
import { getAdminSessionScopeRevision, sessionClient, subscribeAdminSessionScope } from '../api/auth/session_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { orderMutationFlowStore, type RecommendationReplacementFlowState } from '../adapters/orders/order_mutation_flow_store';
import { OrderServiceBeforeRematch } from './OrderServiceBeforeRematch';
import { ServiceBeforeReplacementActions } from './ServiceBeforeReplacementActions';
import type { ServiceBeforeReplacementApplyResult } from '../api/orders/service_before_replacement_client';
import { serviceHandoverHref } from '../adapters/scheduling/service_handover_navigation';

type Props = { allowCancellation?: boolean; caseNo: string; plan: ActiveWaitingDepositPlan; contact: FormalPlanContactState; onClose: () => void;
  onObserved: () => void; onReplacementStarted: () => Promise<void>; onOpenCandidates?: () => void; onEditStateChange: (state: { dirty: boolean; busy: boolean }) => void };
const subscribe = (listener: () => void) => orderMutationFlowStore.subscribe(listener);
type DateBasis = { expected: string[]; matching: string[]; signingBlocker: string | null; reconfirm: boolean };
const emptyBasis: DateBasis = { expected: [], matching: [], signingBlocker: null, reconfirm: false };
const readBasis = async (caseNo: string, signal?: AbortSignal): Promise<DateBasis> => {
  const terms = await ordersQueryClient.getOrderTerms(caseNo, { signal });
  if (terms.case_no !== caseNo) throw new Error('服務日期查詢案件識別不一致。');
  const sync = terms.matching_plan_sync;
  return { expected: [...(sync?.expected_service_dates ?? terms.confirmed_service_dates ?? [])].sort(), matching: [...(sync?.matching_service_dates ?? [])].sort(), reconfirm: sync?.requires_date_reconfirmation === true, signingBlocker: sync?.reason_code === 'signing_or_commitment_locked' ? sync.reason ?? '本案已進入簽約或確認服務，不能撤銷推薦。' : null };
};
const depositProtection = (blockers: string[]) => blockers.includes('deposit_not_zero') ? '本案已有已核銷訂金，透過「服務前更換月嫂」可保留原訂金並安全釋放原檔期重選月嫂。' : blockers.includes('deposit_receipt_unconfirmed') ? '本案訂金狀態尚未確認，請透過「服務前更換月嫂」核對並保護原訂金。' : null;
const releaseBlocker = (blockers: string[]) => {
  const hard = ['recommendation_signing_or_commitment_locked', 'recommendation_service_started', 'recommendation_has_assignment'].find(code => blockers.includes(code))
    ?? blockers.find(code => !['deposit_not_zero', 'deposit_receipt_unconfirmed', 'case_not_in_negotiation'].includes(code));
  switch (hard) {
    case 'recommendation_signing_or_commitment_locked': return '已有正式簽署或服務承諾，請先至契約與簽署核對，不可直接撤銷。';
    case 'recommendation_service_started': return '本案已有正式服務紀錄，請使用服務中換人或代班。';
    case 'recommendation_has_assignment': return '本案已有正式指派，請重新查詢並辦理服務前更換月嫂。';
    default: return hard ? '目前不能釋放檔期：' + blockers.join('、') : null;
  }
};
const depositProtectionError = (error: unknown) => {
  if (!(error instanceof ApiHttpError) || error.retryable || ![400, 409, 422].includes(error.status)) return null;
  if (!['deposit_not_zero', 'deposit_receipt_unconfirmed'].includes(error.code)) return null;
  const blockers = error.typedError?.domain_blockers ?? [];
  return releaseBlocker(blockers) ? null : depositProtection([error.code]);
};
const failure = (error: unknown) => {
  const hard = error instanceof ApiHttpError ? error.typedError?.domain_blockers?.find(code =>
    ['recommendation_signing_or_commitment_locked', 'recommendation_service_started', 'recommendation_has_assignment'].includes(code)) : undefined;
  return hard ? releaseBlocker([hard])! : error instanceof Error ? error.message : '換人操作暫時無法完成。';
};

/** Recommendation replacement never rewrites an effective assignment; each existing owner operation keeps its own receipt. */
export function OrderRecommendationReplacementPanel({ caseNo, plan, contact, onClose, onObserved, onReplacementStarted, onOpenCandidates, onEditStateChange, allowCancellation = true }: Props) {
  const flow = useSyncExternalStore(subscribe, () => orderMutationFlowStore.getRecommendationReplacement(caseNo));
  const staffIdentity = useStaffIdentityLabels();
  const sessionScope = useSyncExternalStore(subscribeAdminSessionScope, getAdminSessionScopeRevision);
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const scopeCurrent = useRef({ caseNo, sessionScope });
  scopeCurrent.current = { caseNo, sessionScope };
  const scopeMatches = () => mounted.current && scopeCurrent.current.caseNo === caseNo && scopeCurrent.current.sessionScope === sessionScope && getAdminSessionScopeRevision() === sessionScope;
  const requireScope = () => { if (!scopeMatches()) throw new Error('案件或登入範圍已切換，請確認原操作結果。'); };
  const [source, setSource] = useState<{ pool: CandidateContactPool; assigned: boolean; started: boolean; basis: DateBasis; protection: string | null } | null>(null);
  const [retry, setRetry] = useState(0);
  const [segmentIndex, setSegmentIndex] = useState(0);
  const [staffId, setStaffId] = useState(0);
  const [reason, setReason] = useState('');
  const [cancelOpen, setCancelOpen] = useState(false);
  const [cancelReason, setCancelReason] = useState('');
  const [lateProtected, setLateProtected] = useState<{ caseNo: string; sessionScope: number; message: string } | null>(null);
  const redirectProtection = lateProtected?.caseNo === caseNo && lateProtected.sessionScope === sessionScope ? lateProtected.message : null;

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [replacementReceipt, setReplacementReceipt] = useState<ServiceBeforeReplacementApplyResult | null>(null);
  const running = useRef(false);
  const segments = [...(plan.segments ?? [])].sort((a, b) => a.sequence - b.sequence);
  const selectedSegment = segments[segmentIndex];
  const expected = source?.basis.expected ?? [];
  const latestStart = expected[0], latestEnd = expected.at(-1);
  const targetStart = segments.length === 1 ? latestStart : selectedSegment?.assignedStartDate;
  const targetEnd = segments.length === 1 ? latestEnd : selectedSegment?.assignedEndDate;
  const multiStale = segments.length > 1 && Boolean(latestStart && latestEnd) && (
    latestStart !== segments[0]?.assignedStartDate || latestEnd !== segments.at(-1)?.assignedEndDate ||
    expected.some(date => !segments.some(segment => segment.assignedStartDate <= date && segment.assignedEndDate >= date))
  );
  const latestChanged = segments.length === 1 && Boolean(latestStart && latestEnd && (latestStart !== selectedSegment?.assignedStartDate || latestEnd !== selectedSegment?.assignedEndDate));
  const canReplace = Boolean(allowCancellation && latestStart && latestEnd && !multiStale && !source?.basis.signingBlocker && !source?.basis.reconfirm);

  const eligible = source?.pool.candidates.filter(candidate => candidate.status === 'active' && candidate.willingness === 'willing'
    && !segments.some(segment => segment.staffId === candidate.staff_id)
    && canReplace && targetStart && targetEnd && candidate.service_start_date <= targetStart
    && candidate.service_end_date >= targetEnd) ?? [];
  useEffect(() => {
    const controller = new AbortController();
    setSource(null); setError(null);
    void Promise.all([ordersQueryClient.getAssignmentPlan(caseNo, { signal: controller.signal }), candidateContactPoolClient.query(caseNo, { signal: controller.signal }), loadActiveStaffIds({ signal: controller.signal })])
      .then(async ([assignment, pool, activeStaffIds]) => {
        if (controller.signal.aborted) return;
        if (assignment.case_no !== caseNo || pool.case_no !== caseNo) throw new Error('換人查詢案件識別不一致。');
        let basis: DateBasis = emptyBasis;
        let protection: string | null = null;
        if (!assignment.service_started && !assignment.assignments.length && !flow) {
          basis = await readBasis(caseNo, controller.signal);
          if (plan.activeLockId !== null) {
            const release = await waitingDepositLockClient.previewRelease(caseNo, plan.planId, plan.activeLockId).catch(caught => {
              protection = depositProtectionError(caught);
              if (!protection) throw caught;
              return null;
            });
            if (release && (release.case_no !== caseNo || release.plan_id !== plan.planId || release.lock_id !== plan.activeLockId)) throw new Error('檔期釋放預覽識別不一致。');
            if (protection && basis.signingBlocker) throw new Error(basis.signingBlocker);
            if (release) {
              const blocker = releaseBlocker(release.blockers ?? []);
              if (blocker) throw new Error(blocker);
              protection = depositProtection(release.blockers ?? []);
              if (protection && basis.signingBlocker) throw new Error(basis.signingBlocker);
              if (!release.apply_allowed && !protection) throw new Error('目前不能釋放檔期：' + (release.blockers ?? []).join('、'));
            }
          }
        }
        if (!controller.signal.aborted) setSource({ pool: { ...pool, candidates: pool.candidates.filter((candidate) => activeStaffIds.has(candidate.staff_id)) }, assigned: assignment.assignments.length > 0, started: assignment.service_started, basis, protection });
      }).catch(caught => { if (!controller.signal.aborted) setError(failure(caught)); });
    return () => controller.abort();
  }, [caseNo, retry, plan.planId, plan.planVersion, plan.activeLockId, sessionScope]);
  useEffect(() => { if (!source?.assigned && !source?.started && !source?.protection) onEditStateChange({ dirty: reason.trim().length > 0 || cancelReason.trim().length > 0 || cancelOpen, busy: busy || flow !== undefined }); }, [reason, cancelReason, cancelOpen, busy, flow, onEditStateChange, source]);
  useEffect(() => () => onEditStateChange({ dirty: false, busy: false }), [onEditStateChange]);

  const inspect = async (cancelOnly = false) => {
    if (running.current || !scopeMatches() || source?.pool.case_no !== caseNo || (cancelOnly ? !allowCancellation || !source || source.assigned || source.started : !eligible.some(candidate => candidate.staff_id === staffId))) return;
    running.current = true; setBusy(true); setError(null);
    try {
      const [freshPlan, freshContact, assignment, pool, freshBasis, activeStaffIds] = await Promise.all([
        waitingDepositLockClient.queryPlan(caseNo), matchingPlanCommunicationClient.queryContactState(caseNo, plan.planId),
        ordersQueryClient.getAssignmentPlan(caseNo), candidateContactPoolClient.query(caseNo), readBasis(caseNo), loadActiveStaffIds(),
      ]);
      requireScope();
      if (freshBasis.signingBlocker) throw new Error(freshBasis.signingBlocker);
      if (assignment.case_no !== caseNo || pool.case_no !== caseNo) throw new Error('換人查詢案件識別不一致。');
      if (assignment.service_started || assignment.assignments.length) throw new Error('本案已有正式指派，請重新查詢並接續正式換人或代班。');
      if (freshPlan.planId !== plan.planId || freshPlan.planVersion !== plan.planVersion || freshPlan.activeLockId !== plan.activeLockId || freshContact.plan.case_no !== caseNo || freshContact.plan.id !== plan.planId || freshContact.plan.communication_version !== contact.plan.communication_version) throw new Error('推薦進度已變更，請更新狀態後再換人。');
      const freshSegments = [...(freshPlan.segments ?? [])].sort((a, b) => a.sequence - b.sequence);
      if (JSON.stringify(freshSegments) !== JSON.stringify(segments)) throw new Error('推薦人員或日期已變更，請更新後再選擇。');
      const target = pool.candidates.find(candidate => candidate.staff_id === staffId && candidate.status === 'active' && candidate.willingness === 'willing');
      if (!cancelOnly && (freshBasis.reconfirm || !target || !activeStaffIds.has(staffId) || !selectedSegment || !targetStart || !targetEnd || target.service_start_date > targetStart || target.service_end_date < targetEnd || JSON.stringify(freshBasis.expected) !== JSON.stringify(expected) || JSON.stringify(freshBasis.matching) !== JSON.stringify(source?.basis.matching))) throw new Error('接任月嫂的意願或服務期間已變更，請重新查詢。');
      let releaseProtection: string | null = null;
      const release = freshPlan.activeLockId === null ? null : await waitingDepositLockClient.previewRelease(caseNo, plan.planId, freshPlan.activeLockId).catch(caught => {
        releaseProtection = depositProtectionError(caught);
        if (!releaseProtection) throw caught;
        return null;
      });
      requireScope();
      if (releaseProtection) { setSource(old => old && { ...old, protection: releaseProtection, basis: freshBasis }); return; }
      if (release && (release.case_no !== caseNo || release.plan_id !== plan.planId || release.lock_id !== freshPlan.activeLockId)) throw new Error('檔期釋放預覽識別不一致。');
      if (release && !release.apply_allowed) {
        const blocker = releaseBlocker(release.blockers ?? []);
        if (blocker) throw new Error(blocker);
        const protection = depositProtection(release.blockers ?? []);
        if (protection) { setSource(old => old && { ...old, protection, basis: freshBasis }); return; }
        throw new Error('目前不能釋放檔期：' + (release.blockers ?? []).join('、'));
      }
      const actor = sessionClient.getUser()?.username.trim();
      if (!actor) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
      const command: RecommendationReplacementFlowState['command'] = { caseNo, planId: plan.planId, expectedVersion: freshContact.plan.communication_version, actor, reason: (cancelOnly ? cancelReason : reason).trim(), cancelOnly, sessionScope, lockId: freshPlan.activeLockId, originalPlan: freshPlan, originalContact: freshContact,
        releaseFingerprint: release?.preview_fingerprint ?? null,
        releaseKey: `recommendation-release-${crypto.randomUUID()}`, cancelKey: `recommendation-cancel-${crypto.randomUUID()}`, createKey: `recommendation-create-${crypto.randomUUID()}`,
        asOf: taipeiDate(), segments: cancelOnly ? [] : freshSegments.map((segment, index) => ({ staff_id: index === segmentIndex ? staffId : segment.staffId, start_date: freshSegments.length === 1 ? targetStart! : segment.assignedStartDate, end_date: freshSegments.length === 1 ? targetEnd! : segment.assignedEndDate })) };
      running.current = false;
      await cancelOriginal({ command, stage: command.lockId === null ? 'cancel' : 'release', released: false, cancelled: false, cancellationEventId: null, receipt: null, error: null }, false);

    } catch (caught) { setError(failure(caught)); }
    finally { running.current = false; setBusy(false); }
  };
  const persist = (value: RecommendationReplacementFlowState) => { requireScope(); orderMutationFlowStore.setRecommendationReplacement(caseNo, value); return value; };
  const handoffDepositProtected = async (value: RecommendationReplacementFlowState) => {
    const [observed, assignment] = await Promise.all([
      waitingDepositLockClient.queryPlan(caseNo), ordersQueryClient.getAssignmentPlan(caseNo),
    ]);
    requireScope();
    const expectedLock = value.released ? null : value.command.lockId;
    if (observed.planId !== value.command.planId || observed.activeLockId !== expectedLock || assignment.case_no !== caseNo) throw new Error('原推薦或檔期已變更，請先核對目前狀態。');
    if (assignment.service_started || assignment.assignments.length > 0) throw new Error('本案已有正式服務或指派，請重新核對正式換人入口。');
    setLateProtected({ caseNo, sessionScope, message: (value.released ? '原檔期已釋放，不會再次釋放或撤銷原命令。' : '') + value.protection });
    // The original command is definitively rejected and its successful release receipt
    // remains in the owner's durable audit log. Rematch has its own preview and command.
    orderMutationFlowStore.clearRecommendationReplacement(caseNo);
  };
  const cancelOriginal = async (value: RecommendationReplacementFlowState, recovering = true) => {
    if (running.current || !scopeMatches()) return;
    running.current = true; setBusy(true); setError(null);
    let current = persist(value);
    try {
      const command = current.command;
      requireScope();
      if (command.caseNo !== caseNo || (command.sessionScope !== undefined && command.sessionScope !== sessionScope)) throw new Error('請以原登入範圍確認操作結果。');
      if (sessionClient.getUser()?.username.trim() !== command.actor) throw new Error('請以原操作帳號確認換人結果。');
      if (current.stage === 'deposit_protected') {
        await handoffDepositProtected(current);
        return;
      }
      if (recovering && !current.cancelled) {
        try {
          const observed = await waitingDepositLockClient.queryPlan(caseNo);
          requireScope();
          if (observed.planId !== command.planId) throw new Error('目前又有其他有效推薦方案，請確認原操作結果後再接續。');
          if (observed.activeLockId !== null && observed.activeLockId !== command.lockId) throw new Error('本案已有新的檔期鎖，請確認原操作結果後再接續。');
        } catch (caught) {
          if (!(caught instanceof ApiHttpError && caught.status === 404)) throw caught;
          if (command.cancelOnly && current.stage === 'cancel') current = persist({ ...current, cancelled: true, stage: 'ready', error: null });
          else if (current.stage !== 'cancel') throw new Error('原推薦已無效，請確認原換人操作結果。');
        }
      }
      if (!current.released && command.lockId !== null && !current.cancelled) {
        let receipt;
        try {
          receipt = await waitingDepositLockClient.release(caseNo, command.planId, command.lockId, command.releaseFingerprint!, command.reason, command.releaseKey, command.actor);
        } catch (caught) {
          const protection = depositProtectionError(caught);
          if (!protection) throw caught;
          current = persist({ ...current, stage: 'deposit_protected', protection, error: null });
          await handoffDepositProtected(current);
          return;
        }
        if (receipt.case_no !== caseNo || receipt.plan_id !== command.planId || receipt.lock_id !== command.lockId || receipt.lock_status !== 'released') throw new Error('檔期釋放回條識別不一致，請確認原操作結果。');
        current = persist({ ...current, released: true, releaseReceipt: receipt, stage: 'cancel', error: null });
      }
      if (!current.cancelled) {
        requireScope();
        current = persist({ ...current, stage: 'cancel' });
        let receipt;
        try {
          receipt = await matchingPlanCommunicationClient.cancelRecommendation(caseNo, command.planId, command.expectedVersion, command.reason, command.cancelKey, command.actor);
        } catch (caught) {
          const protection = depositProtectionError(caught);
          if (!protection) throw caught;
          current = persist({ ...current, stage: 'deposit_protected', protection, error: null });
          await handoffDepositProtected(current);
          return;
        }
        current = persist({ ...current, cancelled: true, cancellationEventId: receipt.event_id, stage: 'ready', error: null });
      }
      try {
        await waitingDepositLockClient.queryPlan(caseNo);
        throw new Error('目前又有其他有效推薦方案，請確認原操作結果後再接續。');
      } catch (caught) { if (!(caught instanceof ApiHttpError && caught.status === 404)) throw caught; }
      const ready = persist({ ...current, stage: 'ready', error: null });
      if (command.cancelOnly) {
        await onReplacementStarted();
        requireScope();
        orderMutationFlowStore.clearRecommendationReplacement(caseNo);
        return;
      }
      running.current = false;
      await createSuccessor(ready);
    } catch (caught) {
      const message = failure(caught); setError(message);
      if (!scopeMatches()) return;
      if (current.stage !== 'deposit_protected' && !current.released && !current.cancelled && caught instanceof ApiHttpError && !caught.retryable && caught.status >= 400 && caught.status < 500 && ![408, 429].includes(caught.status)) {
        orderMutationFlowStore.clearRecommendationReplacement(caseNo);
      } else persist({ ...current, error: message });
    } finally { running.current = false; setBusy(false); }
  };
  const createSuccessor = async (value: RecommendationReplacementFlowState) => {
    if (running.current || !scopeMatches() || !value.cancelled || value.command.cancelOnly) return;
    running.current = true; setBusy(true); setError(null);
    let current = persist({ ...value, stage: value.receipt ? 'observe' : 'create', error: null });
    try {
      const command = { caseNo, actor: value.command.actor, asOf: value.command.asOf, key: value.command.createKey, segments: value.command.segments };
      if (value.command.caseNo !== caseNo || (value.command.sessionScope !== undefined && value.command.sessionScope !== sessionScope)) throw new Error('請以原登入範圍確認操作結果。');
      if (sessionClient.getUser()?.username.trim() !== command.actor) throw new Error('請以原操作帳號接續新推薦。');
      let receipt = current.receipt;
      if (!receipt) {
        try { receipt = await matchingCandidateWorkflowClient.queryMatchingPlanReceipt(command); }
        catch (caught) {
          if (!(caught instanceof ApiHttpError && caught.status === 404)) throw caught;
          requireScope();
          receipt = command.segments.length === 1 ? await matchingCandidateWorkflowClient.createSingleCaregiverPlan(command) : await matchingCandidateWorkflowClient.createMatchingPlan(command);
        }
        current = persist({ ...current, receipt, stage: 'observe' });
      }
      if (receipt.case_no !== caseNo || receipt.actor !== command.actor || receipt.event_key !== command.key || receipt.as_of !== command.asOf
        || receipt.segments.length !== command.segments.length || receipt.segments.some((segment, index) => segment.staff_id !== command.segments[index].staff_id || segment.assigned_start_date !== command.segments[index].start_date || segment.assigned_end_date !== command.segments[index].end_date)) throw new Error('新推薦回條與原操作不一致，請重新讀取原結果。');
      const observed = await waitingDepositLockClient.queryPlan(caseNo);
      if (observed.planId !== receipt.plan_id || (observed.planVersion ?? -1) < receipt.version || observed.segments?.length !== command.segments.length
        || [...observed.segments].sort((a, b) => a.sequence - b.sequence).some((segment, index) => segment.staffId !== command.segments[index].staff_id || segment.assignedStartDate !== command.segments[index].start_date || segment.assignedEndDate !== command.segments[index].end_date)) throw new Error('新推薦已建立，但回讀尚未確認原人員與日期，請重新讀取。');
      requireScope();
      orderMutationFlowStore.clearRecommendationReplacement(caseNo); onObserved();
    } catch (caught) {
      const message = failure(caught); setError(message);
      if (scopeMatches()) persist({ ...current, error: message, stage: !current.receipt && caught instanceof ApiHttpError && caught.status === 409 && caught.code === 'matching_plan_staff_occupancy_conflict' ? 'reselect' : current.stage });
    }
    finally { running.current = false; setBusy(false); }
  };
  const reselectSuccessor = async (value: RecommendationReplacementFlowState) => {
    if (running.current || !scopeMatches() || value.stage !== 'reselect') return;
    running.current = true; setBusy(true); setError(null);
    try {
      const command = { caseNo, actor: value.command.actor, asOf: value.command.asOf, key: value.command.createKey, segments: value.command.segments };
      if (value.command.caseNo !== caseNo || (value.command.sessionScope !== undefined && value.command.sessionScope !== sessionScope)) throw new Error('請以原登入範圍確認操作結果。');
      if (sessionClient.getUser()?.username.trim() !== command.actor) throw new Error('請以原操作帳號確認換人結果。');
      try {
        const receipt = await matchingCandidateWorkflowClient.queryMatchingPlanReceipt(command);
        persist({ ...value, receipt, stage: 'observe', error: null });
        return;
      } catch (caught) { if (!(caught instanceof ApiHttpError && caught.status === 404)) throw caught; }
      try {
        await waitingDepositLockClient.queryPlan(caseNo);
        throw new Error('本案已有其他有效推薦，請先確認目前推薦狀態。');
      } catch (caught) { if (!(caught instanceof ApiHttpError && caught.status === 404)) throw caught; }
      requireScope();
      await onReplacementStarted();
      if (scopeMatches()) orderMutationFlowStore.clearRecommendationReplacement(caseNo);
    } catch (caught) { const message = failure(caught); setError(message); if (scopeMatches()) persist({ ...value, error: message }); }
    finally { running.current = false; setBusy(false); }
  };
  useUnsavedDraft('更換推薦月嫂', { '照護段': segmentIndex, '月嫂': staffId, '原因': reason, '撤銷原因': cancelReason }, { busy: busy || flow !== undefined, resetKey: replacementReceipt });

  if (source?.started) return <section className="formal-recommendation-inline-form"><h4>本案已有實際服務</h4><p>更換接續人員時，請辦理服務中換人，保留原月嫂的服務與付款紀錄。</p><a href={serviceHandoverHref(caseNo)}>前往服務中換人 →</a><a href={`#order-workbench-v2?case=${encodeURIComponent(caseNo)}&work=service&staffing=upcoming`}>辦理臨時代班 →</a></section>;
  const continueReplacement = async (result: ServiceBeforeReplacementApplyResult) => {
    setReplacementReceipt(result); setError(null); setBusy(true);
    try {
      if (result.readback.case_no !== caseNo || !['applied', 'replayed'].includes(result.status)) throw new Error('換人回條與本案不一致，請重新確認原操作結果。');
      await onReplacementStarted();
    } catch (caught) { setError(failure(caught)); }
    finally { setBusy(false); }
  };
  if (!flow && (redirectProtection || (source?.protection && !source.assigned))) return <>
    <p role="status">{redirectProtection || source?.protection}</p>
    <OrderServiceBeforeRematch caseNo={caseNo} requireUnsigned onClose={onClose}
      onBusyChange={value => onEditStateChange({ dirty: false, busy: value })}
      onObserved={async receipt => {
        requireScope();
        if (receipt.case_no !== caseNo) throw new Error('換人回條與本案不一致。');
        const pool = await candidateContactPoolClient.query(caseNo);
        requireScope();
        if (pool.case_no !== caseNo) throw new Error('候選池回讀與本案不一致。');
        await onReplacementStarted();
      }} />
  </>;
  if (!flow && source?.assigned) return <>
    <ServiceBeforeReplacementActions caseNo={caseNo} initialScenario="R-04" hideScenarioPicker onEditStateChange={onEditStateChange} onCommitted={continueReplacement} onSubstitutionReferral={() => { window.location.hash = serviceHandoverHref(caseNo); }} />
    {error && replacementReceipt && <div role="alert"><p>{error}</p><button type="button" disabled={busy} onClick={() => void continueReplacement(replacementReceipt)}>重新讀取換人後的推薦進度</button></div>}
  </>;
  return <section className="formal-recommendation-inline-form" aria-label="更換月嫂">
    <header className="formal-recommendation-summary"><h4>更換月嫂</h4>{!flow && <button type="button" disabled={busy} onClick={onClose}>取消</button>}</header>
    {!source && !error && <p role="status">正在確認本案指派與可接任人選…</p>}
    {error && <div role="alert">{error}{!flow && !source && <button type="button" onClick={() => setRetry(value => value + 1)}>重新查詢</button>}</div>}
    {flow ? <>
      {flow.stage === 'deposit_protected' ? <><p>原操作已明確受訂金保護拒絕；只重新讀取目前狀態，不再執行原撤銷或釋放。</p><button type="button" disabled={busy} onClick={() => void cancelOriginal(flow)}>重新讀取服務前換人</button></>
      : flow.stage === 'reselect' ? <><p>新推薦因檔期衝突未能建立。原推薦與回覆紀錄已保留；請改選月嫂，或調整服務日期後重新查詢。</p><button type="button" disabled={busy} onClick={() => void reselectSuccessor(flow)}>返回改選月嫂</button></>
        : flow.stage === 'ready' && !flow.error && !flow.command.cancelOnly ? <><p>換人已啟動，原推薦與回覆紀錄已保留。請接續建立新推薦，再交由客戶確認。</p><button className="formal-recommendation-primary" type="button" disabled={busy} onClick={() => void createSuccessor(flow)}>建立新推薦並交客戶確認</button></>
        : <><p>原操作結果尚需確認；保留原人員、日期及操作編號，不重複建立新操作。</p><button type="button" disabled={busy} onClick={() => void (flow.cancelled && flow.stage !== 'ready' && !flow.command.cancelOnly ? createSuccessor(flow) : cancelOriginal(flow))}>{flow.stage === 'observe' ? '重新讀取新推薦結果' : '重新確認原換人操作'}</button></>}
    </> : source && <>
      {<>
          {allowCancellation && !source.basis.signingBlocker && <><button type="button" disabled={busy} onClick={() => setCancelOpen(value => !value)}>撤銷目前方案（退回重選／改多月嫂）</button>{cancelOpen && <section aria-label="撤銷目前推薦方案"><p>撤銷後將釋放等待訂金鎖並取消目前推薦方案，原溝通與回覆紀錄保留；接著可於此處重新建立單月嫂或多月嫂方案，或回到「尋找月嫂與詢問意願」詢問新人選。</p><label>撤銷原因（選填）<textarea value={cancelReason} maxLength={255} disabled={busy} onChange={event => setCancelReason(event.target.value)} /></label><button type="button" disabled={busy} onClick={() => void inspect(true)}>確認撤銷目前方案</button></section>}</>}
          {source.basis.signingBlocker && <p role="alert">{source.basis.signingBlocker}</p>}
          {!source.basis.signingBlocker && !source.basis.reconfirm && !latestStart && <p role="status">尚未讀到案件最新預期服務日期，請先確認服務日期再選擇接任月嫂。</p>}
          {source.basis.reconfirm && <p role="status">案件服務日期需重新確認，請先確認服務日期再更換；也可撤銷目前方案後重新配置。</p>}
          {latestChanged && !source.basis.reconfirm && <p role="status">案件服務期間已變更為 {latestStart} ～ {latestEnd}，更換後的新推薦方案將直接套用此最新期間。</p>}
          {multiStale && <p role="alert">案件總期間已變更，請先點「撤銷目前方案」再重新設定各段月嫂日期。</p>}
          {segments.length > 1 && <label>要更換的服務段落<select value={segmentIndex} disabled={busy} onChange={event => { setSegmentIndex(Number(event.target.value)); setStaffId(0); }}>{segments.map((segment, index) => ({ segment, index })).sort((a, b) => staffIdentity.compare(a.segment.staffId, b.segment.staffId)).map(({ segment, index }) => <option key={segment.segmentId} value={index}>第 {index + 1} 段・{staffIdentity.label(segment.staffId, contact.segments.find(item => item.segment_id === segment.segmentId)?.staff_name, contact.segments.find(item => item.segment_id === segment.segmentId)?.staff_union_no)}</option>)}</select></label>}
          <fieldset aria-label="選擇新月嫂"><legend>選擇新月嫂</legend>{[...eligible].sort((a, b) => compareStaffUnionNumbers({ id: a.staff_id, unionNo: a.staff_union_no }, { id: b.staff_id, unionNo: b.staff_union_no })).map(candidate => <label key={candidate.id} className="formal-recommendation-replacement-option"><input type="radio" name={`replacement-${caseNo}`} value={candidate.staff_id} checked={staffId === candidate.staff_id} disabled={busy} onChange={() => setStaffId(candidate.staff_id)} /><span><strong>{staffIdentity.label(candidate.staff_id, candidate.staff_name, candidate.staff_union_no)}</strong><small>{candidate.service_start_date} ～ {candidate.service_end_date}</small></span><span>已願意承接</span></label>)}{canReplace && eligible.length === 0 && <p>目前沒有符合此段期間、且已願意承接的新月嫂。請先到「尋找月嫂與詢問意願」新增並確認人選。{onOpenCandidates && <button type="button" disabled={busy} onClick={onOpenCandidates}>前往尋找月嫂與詢問意願</button>}</p>}</fieldset>
          <label>換人原因（選填）<textarea value={reason} maxLength={255} disabled={busy} onChange={event => setReason(event.target.value)} placeholder="請填寫客戶要求或月嫂通知內容" /></label><button className="formal-recommendation-primary" type="button" disabled={busy || !staffId || !canReplace} onClick={() => void inspect()}>儲存更換</button>
        </>}
    </>}
  </section>;
}
