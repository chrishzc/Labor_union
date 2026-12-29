import { useUnsavedNavigation } from './UnsavedChanges';
import { useStaffIdentityLabels } from './StaffIdentityProvider';
import type { OrderWorkbenchScope } from '../api/orders/order_core_stage_projection_client';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type FC } from 'react';
import { orderMutationFlowStore } from '../adapters/orders/order_mutation_flow_store';
import { serviceDatesNeedCompletion } from '../adapters/orders/service_date_start_flow';
import { hasActualServiceRecord } from '../adapters/orders/candidate_matching_service_state';
import './OrderWorkbenchV2Drawer.css';
import '../pages/OrdersPage.css';
import { historicalAdoptionEvidenceClient } from '../api/orders/historical_adoption_evidence_client';
import type { HistoricalOrderAdoptionEvidence } from '../api/orders/historical_adoption_evidence_schemas';
import {
  historicalServiceAccountingClient,
  type HistoricalServiceAccountingQuery,
} from '../api/orders/historical_service_accounting_client';
import { orderCoreStageProjectionClient } from '../api/orders/order_core_stage_projection_client';
import type {
  CoreStageBranchType,
  CoreStageCode,
  CoreStageProjection,
  OrderCoreStageTimeline,
} from '../api/orders/order_core_stage_projection_schemas';
import { ordersQueryClient } from '../api/orders/order_query_client';
import { OrderConflictError } from '../api/orders/order_query_errors';
import type { AssignmentPlan, OrderDetail, OrderTerms } from '../api/orders/order_query_schemas';
import { coreStageSubstatusLabel } from '../adapters/orders/order_core_stage_projection_adapter';
import type { OrderSummaryCardViewModel } from '../adapters/orders/order_summary_adapter';
import { MatchingPlanSyncNotice } from './MatchingPlanSyncNotice';
import { matchingPlanNeedsAttention } from '../api/orders/matching_plan_sync_schemas';
import { ContractExternalSigningActions } from './ContractExternalSigningActions';
import { OrderAssignmentPlanPanel } from './OrderAssignmentPlanPanel';
import { OrderServiceAttributionPanel } from './OrderServiceAttributionPanel';
import { OrderAttributionFundingReview } from './OrderAttributionFundingReview';
import { HistoricalServiceAttributionPanel } from './HistoricalServiceAttributionPanel';
import { OrderCandidateContactStatusPanel } from './OrderCandidateContactStatusPanel';
import { LineScopedNotificationStatus, OpeningGreetingGroupCheck } from './LineNotificationWorkStatus';
import { taipeiDate } from '../shared/taipeiTime';
import { OrderCandidateQueryPanel } from './OrderCandidateQueryPanel';
import { OrderMultiCaregiverPlanPanel } from './OrderMultiCaregiverPlanPanel';
import { defaultMatchingFilterPolicy, type MatchingFilterPolicy } from '../api/scheduling/matching_candidate_workflow_client';
import { matchingPlanCommunicationClient } from '../api/scheduling/matching_plan_communication_client';
import { waitingDepositLockClient } from '../api/scheduling/waiting_deposit_lock_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { OrderFormalRecommendationPanel } from './OrderFormalRecommendationPanel';
import { OrderServiceBeforeRematch } from './OrderServiceBeforeRematch';
import type { ServiceBeforeRematchReceipt } from '../api/orders/service_before_rematch_client';
import { candidateContactPoolClient } from '../api/scheduling/candidate_contact_pool_client';
import { OrderIntakeRepairPanel } from './OrderIntakeRepairPanel';
import { OrderAutomaticCompletionStatus } from './OrderAutomaticCompletionStatus';
import { ServiceArrangementDepositGate } from './ServiceArrangementDepositGate';
import { OrderServiceDatesPanel } from './OrderServiceDatesPanel';
import { OrderWorkbenchV2OwnerContext } from './OrderWorkbenchV2OwnerContext';
import { serviceHandoverHref } from '../adapters/scheduling/service_handover_navigation';
import { isCancellationTerminalStatus, OrderCancellationPanel } from './OrderCancellationPanel';
import { OrderActualStartPanel } from './OrderActualStartPanel';
import { CandidateInquiryDialog } from './CandidateInquiryDialog';

export type WorkbenchCaseReadbackScope = 'calendar' | 'actual-start-date' | 'matching';

interface OrderWorkbenchV2DrawerProps {
  caseNo: string;
  branchType: CoreStageBranchType;
  summary?: OrderSummaryCardViewModel;
  workbenchScope?: OrderWorkbenchScope;
  homeNavigationRequest?: number;
  openUpcomingStaffing?: boolean;
  onClose: (reason?: 'unconfirmed-operation') => void;
  onObserved?: (scope?: WorkbenchCaseReadbackScope) => void;
}

type ReadState<T> =
  | { status: 'loading' }
  | { status: 'ready'; data: T }
  | { status: 'error'; message: string }
  | { status: 'skipped' };

type HistoricalRestartState =
  | { status: 'idle'; message: null }
  | { status: 'applying'; message: null }
  | { status: 'completed'; message: string }
  | { status: 'error'; message: string };

const WORK_GROUPS = [
  { id: 'intake', title: '確認客戶與服務需求', description: '確認基本服務需求；待補資料與可先辦事項分開處理。', stages: ['intake_validation'] },
  { id: 'matching', title: '尋找月嫂與詢問意願', description: '新增人選、寄送案件資訊，再記錄初步接案意願。', stages: ['matching_pool', 'caregiver_line_delivery', 'caregiver_willingness_reply'] },
  { id: 'recommendation', title: '推薦月嫂給客戶確認', description: '工會選定推薦人選，核對月嫂正式方案意願，再送交客戶確認接受或拒絕。', stages: ['formal_recommendation'] },
  { id: 'contracts', title: '辦理契約與簽署', description: '在瀏覽器預覽、列印或另存契約 PDF，送交外部平台簽署後，回收客戶與所有現行月嫂的簽署文件。', stages: ['external_signing_dispatch', 'external_signing_completion'] },
  { id: 'service', title: '確認服務日期與排班', description: '', stages: ['confirmed_service_dates', 'formal_service', 'service_completion'] },
] as const;
type WorkGroup = typeof WORK_GROUPS[number]['id'];


function workGroupStatus(
  stages: readonly { status: string }[],
): '已完成' | '可辦理' | '需要處理' | '等待資料' {
  if (stages.length > 0 && stages.every((stage) => stage.status === 'completed')) return '已完成';
  if (stages.some((stage) => stage.status === 'blocked')) return '需要處理';
  if (stages.some((stage) => stage.status === 'not_started' || stage.status === 'in_progress')) return '可辦理';
  if (stages.some((stage) => stage.status === 'completed')) return '可辦理';
  return '等待資料';
}


const loading = <T,>(): ReadState<T> => ({ status: 'loading' });

function errorMessage(error: unknown): string {
  if (error instanceof OrderConflictError) {
    const missingField: Record<string, string> = {
      order_terms_start_date_required: '約定服務開始日',
      order_terms_service_days_required: '服務天數',
      order_terms_service_hours_per_day_required: '每日服務時數',
      order_terms_floor_fee_required: '樓層加給總額',
    };
    if (missingField[error.code]) return `尚未填寫${missingField[error.code]}，目前無法開啟完整服務條件。`;
  }
  return error instanceof Error && error.message.trim()
    ? error.message.trim()
    : '正式唯讀資料查詢失敗';
}

function historicalAccountingReadErrorMessage(error: unknown): string {
  if (error instanceof ApiHttpError && error.status === 409) {
    switch (error.code) {
      case 'historical_client_payment_terms_missing':
        return '本案缺少客戶付款條款，請先核對個案計價。';
      case 'historical_payroll_rate_policy_missing':
        return '本案缺少月嫂薪資費率，請先核對月嫂計薪費率。';
    }
  }
  return errorMessage(error);
}

function timelineForCase(
  page: Awaited<ReturnType<typeof orderCoreStageProjectionClient.getCoreStageTimelines>>,
  caseNo: string,
): OrderCoreStageTimeline {
  const exact = page.items.filter((item) => item.case_no === caseNo);
  if (exact.length !== 1) throw new Error(`正式十三階段查詢未唯一命中案件 ${caseNo}`);
  return exact[0]!;
}

function historicalCurrentOwnerStage(timeline: OrderCoreStageTimeline): CoreStageProjection | null {
  const code = timeline.historical_current_owner_stage_code ?? null;
  if (code === null) return null;
  const stage = timeline.core_stages.find((item) => item.code === code);
  if (!stage) throw new Error('historical current owner stage 不存在於正式十三階段投影。');
  if (stage.source.owner === 'Historical Orders') {
    throw new Error('immutable historical baseline 不得冒充目前正式 owner stage。');
  }
  return stage;
}

function evidencePeriod(evidence: HistoricalOrderAdoptionEvidence): string {
  if (evidence.source_period_availability === 'unavailable') return '來源服務期間未保留';
  return `${evidence.source_start_date ?? '開始日未保留'} → ${evidence.source_end_date ?? '結束日未保留'}`;
}

export const OrderWorkbenchV2Drawer: FC<OrderWorkbenchV2DrawerProps> = ({
  caseNo,
  branchType,
  summary,
  workbenchScope = 'in_progress',
  homeNavigationRequest = 0,
  openUpcomingStaffing = false,
  onClose,
  onObserved,
}) => {
  const requestSequence = useRef(0);
  const restartDetailReadback = useRef<{ caseNo: string; revision: number } | null>(null);
  const staffIdentity = useStaffIdentityLabels();
  const [refreshRevision, setRefreshRevision] = useState(0);
  const [matchingTimelineRevision, setMatchingTimelineRevision] = useState(0);
  const [candidatePoolRevision, setCandidatePoolRevision] = useState(0);
  const [serviceDatesCalculationRevision, setServiceDatesCalculationRevision] = useState(() => new URLSearchParams(window.location.hash.split('?')[1] ?? '').get('recalculate') === '1' ? 1 : 0);
  const [factsRefreshing, setFactsRefreshing] = useState(true);
  const [matchingSyncBusy, setMatchingSyncBusy] = useState(false);
  const [matchingSyncResult, setMatchingSyncResult] = useState<{caseNo: string; result: import('../api/orders/matching_plan_sync_schemas').MatchingPlanSync} | null>(null);
  const [timeline, setTimeline] = useState<ReadState<OrderCoreStageTimeline>>(loading);
  const [detail, setDetail] = useState<ReadState<OrderDetail>>(loading);
  const [terms, setTerms] = useState<ReadState<OrderTerms>>(loading);
  const [assignmentPlan, setAssignmentPlan] = useState<ReadState<AssignmentPlan>>(loading);
  const [selectedStaff, setSelectedStaff] = useState<ReadState<{ staff_id: number; staff_name?: string | null; staff_union_no?: string | null }[]>>({ status: 'skipped' });
  const [historicalOpenCase, setHistoricalOpenCase] = useState<string | null>(null);
  const historicalOpen = branchType === 'historical' && historicalOpenCase === caseNo;
  const [historicalEvidence, setHistoricalEvidence] = useState<ReadState<HistoricalOrderAdoptionEvidence>>({ status: 'skipped' });
  const [historicalAccounting, setHistoricalAccounting] = useState<ReadState<HistoricalServiceAccountingQuery>>({ status: 'skipped' });
  const [historicalRestart, setHistoricalRestart] = useState<HistoricalRestartState>({ status: 'idle', message: null });
  const [selectedGroup, setSelectedGroup] = useState<WorkGroup | null>(() => {
    if (openUpcomingStaffing) return 'service';
    const requested = new URLSearchParams(window.location.hash.split('?')[1] ?? '').get('work');
    return WORK_GROUPS.find(group => group.id === requested)?.id ?? null;
  });
  const [visitedGroups, setVisitedGroups] = useState<WorkGroup[]>([]);
  const [addingCandidates, setAddingCandidates] = useState(false);
  const [candidateAddState, setCandidateAddState] = useState({ dirty: false, busy: false });
  const [candidateContactState, setCandidateContactState] = useState({ dirty: false, busy: false });
  const [matchingView, setMatchingView] = useState<'candidates' | 'multi'>('candidates');
  const [multiOpened, setMultiOpened] = useState(false);
  const [multiBusy, setMultiBusy] = useState(false);
  const [multiFilters, setMultiFilters] = useState<MatchingFilterPolicy>(() => ({ ...defaultMatchingFilterPolicy }));
  const [recommendationState, setRecommendationState] = useState({ dirty: false, busy: false });
  const [recommendedCandidateId, setRecommendedCandidateId] = useState<number | undefined>();
  const [focusedCandidateId, setFocusedCandidateId] = useState<number | undefined>();
  const [historicalArrangementPending, setHistoricalArrangementPending] = useState(false);
  const [boundStaff, setBoundStaff] = useState<{ staff_id: number; staff_name: string }[]>([]);
  const pageHeadingRef = useRef<HTMLHeadingElement>(null);
  useEffect(() => { pageHeadingRef.current?.focus(); }, [caseNo]);
  const [rematchCase, setRematchCase] = useState<string | null>(null);
  const [rematchNotice, setRematchNotice] = useState<ServiceBeforeRematchReceipt | null>(null);
  const [serviceConfirmationState, setServiceConfirmationState] = useState({ dirty: false, busy: false });
  const [depositBusy, setDepositBusy] = useState(false);
  const [operation, setOperation] = useState<'cancellation' | 'historical-unserved' | 'reopen' | 'actual-start' | null>(null);
  const [operationBusy, setOperationBusy] = useState(false);
  const [editingCompletedDates, setEditingCompletedDates] = useState(false);
  const [historicalSaveMessage, setHistoricalSaveMessage] = useState('');
  const [attributionOpenOverride, setAttributionOpenOverride] = useState<boolean | null>(null);
  useEffect(() => {
    setHistoricalSaveMessage('');
    setHistoricalOpenCase(null);
    setHistoricalEvidence({ status: 'skipped' });
    setHistoricalAccounting({ status: 'skipped' });
    setEditingCompletedDates(false);
    setAttributionOpenOverride(null);
  }, [caseNo]);
  const operationDialogRef = useRef<HTMLDialogElement>(null);
  const headerActionRef = useRef<HTMLButtonElement>(null);
  const caseOperation = operation === 'cancellation' || operation === 'historical-unserved';
  useEffect(() => {
    if (!caseOperation) return;
    const dialog = operationDialogRef.current!;
    dialog.showModal();
    return () => {
      dialog.close();
      headerActionRef.current?.focus();
    };
  }, [caseOperation]);
  const datesPending = useSyncExternalStore(
    (listener) => orderMutationFlowStore.subscribe(listener),
    () => serviceDatesNeedCompletion(caseNo),
  );
  const operationBusyRef = useRef(false);
  const onOperationBusyChange = useCallback((busy: boolean) => {
    operationBusyRef.current = busy;
    setOperationBusy(busy);
  }, []);
  const refreshFacts = useCallback(() => {
    setRefreshRevision((revision) => revision + 1);
    onObserved?.();
  }, [onObserved]);
  const refreshMatchingTimeline = useCallback(() => {
    setMatchingTimelineRevision(value => value + 1);
    onObserved?.('matching');
  }, [onObserved]);
  const refreshSchedulingFacts = useCallback(() => {
    setRefreshRevision((revision) => revision + 1);
    onObserved?.('calendar');
  }, [onObserved]);
  const { requestLeave, pending: leavePending } = useUnsavedNavigation();
  const guardedClose = useCallback(() => {
    if (operationBusyRef.current) return;
    requestLeave(() => {
      const outcomes = [
        orderMutationFlowStore.getActualStart(caseNo)?.status,
        orderMutationFlowStore.getFormalManualResponse(caseNo)?.status,
        orderMutationFlowStore.getExternalSigningHandoff(caseNo)?.status,
        orderMutationFlowStore.getExternalSigningUnsignedPreparation(caseNo)?.status,
      ];
      if (historicalRestart.status === 'error'
        || outcomes.some(status => status === 'outcome_unknown' || status === 'observation_failed')) {
        onClose('unconfirmed-operation');
      } else {
        onClose();
      }
    });
  }, [caseNo, historicalRestart.status, onClose, requestLeave]);

  useEffect(() => {
    setSelectedStaff(branchType === 'normal' ? loading() : { status: 'skipped' });
  }, [branchType, caseNo]);

  useEffect(() => {
    const requestId = requestSequence.current + 1;
    requestSequence.current = requestId;
    const controller = new AbortController();
    const current = () => !controller.signal.aborted && requestSequence.current === requestId;
    setFactsRefreshing(true);
    const readback = restartDetailReadback.current;
    const hasRestartDetail = readback?.caseNo === caseNo && readback.revision === refreshRevision;
    let pendingReads = hasRestartDetail ? 2 : 3;
    const finished = () => {
      pendingReads -= 1;
      if (pendingReads === 0 && current()) setFactsRefreshing(false);
    };

    if (refreshRevision === 0) {

      setDetail(loading());
      setTerms(loading());
      setAssignmentPlan(loading());
      setHistoricalRestart({ status: 'idle', message: null });

    }
    if (!hasRestartDetail) {
      void ordersQueryClient.getOrderDetail(caseNo, { signal: controller.signal })
        .then((data) => { if (current()) setDetail({ status: 'ready', data }); })
        .catch((error) => { if (current()) setDetail({ status: 'error', message: errorMessage(error) }); })
        .finally(finished);
    }

    void ordersQueryClient.getOrderTerms(caseNo, { signal: controller.signal })
      .then((data) => { if (current()) setTerms({ status: 'ready', data }); })
      .catch((error) => { if (current()) setTerms({ status: 'error', message: errorMessage(error) }); })
      .finally(finished);

    void ordersQueryClient.getAssignmentPlan(caseNo, { signal: controller.signal })
      .then((data) => {
        if (!current()) return;
        setAssignmentPlan({ status: 'ready', data });
        if (branchType !== 'normal' || data.assignments.length > 0) return;
        void waitingDepositLockClient.queryPlan(caseNo, controller.signal)
          .then(async (plan) => {
            if (!current()) return;
            const segments = plan.segments ?? [];
            if (segments.length === 0) {
              setSelectedStaff({ status: 'ready', data: [] });
              return;
            }
            const contact = await matchingPlanCommunicationClient.queryContactState(caseNo, plan.planId);
            if (!current()) return;
            if (contact.plan.id !== plan.planId || contact.plan.case_no !== caseNo) {
              throw new Error('媒合人選與目前案件不一致。');
            }
            const staff = [...segments].sort((a, b) => a.sequence - b.sequence).map(segment => {
              const person = contact.segments.find(item => item.segment_id === segment.segmentId && item.staff_id === segment.staffId);
              return { staff_id: segment.staffId, staff_name: person?.staff_name, staff_union_no: person?.staff_union_no };
            });
            setSelectedStaff({ status: 'ready', data: staff });
          })
          .catch((error) => {
            if (!current()) return;
            setSelectedStaff(error instanceof ApiHttpError && error.status === 404
              ? { status: 'ready', data: [] } : { status: 'error', message: errorMessage(error) });
          });
      })
      .catch((error) => { if (current()) setAssignmentPlan({ status: 'error', message: errorMessage(error) }); })
      .finally(finished);

    return () => {
      controller.abort();
      if (requestSequence.current === requestId) requestSequence.current += 1;
    };
  }, [branchType, caseNo, refreshRevision]);

  useEffect(() => {
    const controller = new AbortController();
    setTimeline(current => current.status === 'ready' && current.data.case_no !== caseNo ? loading() : current);
    void orderCoreStageProjectionClient.getCoreStageTimelines({
      page_size: 1,
      lifecycle_scope: 'all',
      case_no: caseNo,
    }, { signal: controller.signal })
      .then((page) => { if (!controller.signal.aborted) setTimeline({ status: 'ready', data: timelineForCase(page, caseNo) }); })
      .catch((error) => { if (!controller.signal.aborted) setTimeline({ status: 'error', message: errorMessage(error) }); });

    return () => controller.abort();
  }, [caseNo, refreshRevision, matchingTimelineRevision]);

  useEffect(() => {
    if (!historicalOpen) return;
    const controller = new AbortController();
    setHistoricalEvidence(current => current.status === 'ready' ? current : loading());
    setHistoricalAccounting(current => current.status === 'ready' ? current : loading());
    void historicalServiceAccountingClient.query(caseNo)
      .then(data => {
        if (!controller.signal.aborted) setHistoricalAccounting({ status: 'ready', data });
      })
      .catch(error => {
        if (!controller.signal.aborted) setHistoricalAccounting({ status: 'error', message: historicalAccountingReadErrorMessage(error) });
      });
    void historicalAdoptionEvidenceClient.queryByCase(caseNo, { signal: controller.signal })
      .then(data => {
        if (!controller.signal.aborted) setHistoricalEvidence({ status: 'ready', data });
      })
      .catch(error => {
        if (!controller.signal.aborted) setHistoricalEvidence({ status: 'error', message: errorMessage(error) });
      });
    return () => controller.abort();
  }, [caseNo, historicalOpen, refreshRevision]);

  const restartHistoricalOrderIntoNormalFlow = async () => {
    if (branchType !== 'historical' || historicalRestart.status === 'applying') return;
    setHistoricalRestart({ status: 'applying', message: null });
    try {
      const preview = await historicalServiceAccountingClient.previewPrecisionRestart(caseNo);
      if (preview.blockers.length > 0) {
        throw new Error(`目前不可重啟正常流程：${preview.blockers.join('、')}`);
      }
      const receipt = await historicalServiceAccountingClient.applyPrecisionRestart(
        preview,
        '工會人員從案件處理頁 選擇重啟正常流程',
      );
      if (receipt.lifecycle_status !== '訂單成立') {
        throw new Error('重啟後狀態不是正常「訂單成立」，已停止後續操作。');
      }
      const observed = await ordersQueryClient.getOrderDetail(caseNo);
      if (observed.order_status !== '訂單成立') {
        throw new Error('重啟收據已回傳，但正式案件回讀尚未觀察到「訂單成立」。');
      }
      requestSequence.current += 1;
      restartDetailReadback.current = { caseNo, revision: refreshRevision + 1 };
      setDetail({ status: 'ready', data: observed });
      setHistoricalRestart({
        status: 'completed',
        message: receipt.replayed
          ? '此案件先前已重啟正常流程；已接續到服務日期精算。'
          : '已重啟正常流程並正式回讀；已接續到服務日期精算。',
      });
      openGroup('service');
      setServiceDatesCalculationRevision((revision) => revision + 1);
      refreshSchedulingFacts();
    } catch (error) {
      setHistoricalRestart({ status: 'error', message: errorMessage(error) });
    }
  };

  const blockers = timeline.status === 'ready'
    ? timeline.data.core_stages.flatMap((stage) => stage.blockers.map((notice) => ({
      key: `${stage.code}:${notice.code}`,
      stageCode: stage.code,
      stage: stage.label,
      message: notice.message,
    })))
    : [];
  const warnings = timeline.status === 'ready'
    ? timeline.data.core_stages.flatMap((stage) => stage.warnings.map((notice) => ({
      key: `${stage.code}:${notice.code}`,
      stageCode: stage.code,
      stage: stage.label,
      message: notice.message,
    })))
    : [];
  const currentHistoricalOwner = timeline.status === 'ready' && branchType === 'historical'
    ? historicalCurrentOwnerStage(timeline.data)
    : null;
  const terminalStatus = timeline.status === 'ready' && isCancellationTerminalStatus(timeline.data.lifecycle_status);
  const establishedUnserved = timeline.status === 'ready' && timeline.data.lifecycle_status === '成立後未服務';
  const pendingTerminationSettlement = establishedUnserved
    ? timeline.data.core_stages.filter(stage => ['client_settlement', 'staff_payout'].includes(stage.code) && stage.status !== 'completed')
    : [];
  const completedService = timeline.status === 'ready' && timeline.data.lifecycle_status === '訂單完成';
  const showCompletion = timeline.status === 'ready' && ['訂單完成', '歷史訂單－服務完成', '歷史訂單－帳務完成'].includes(timeline.data.lifecycle_status);
  const completionStage = timeline.status === 'ready' ? timeline.data.core_stages.find(stage => stage.code === 'service_completion') : undefined;
  const historicalBinding = timeline.status === 'ready' && timeline.data.core_stages.some(stage =>
    stage.code === 'formal_recommendation' && stage.source.identity?.startsWith('historical-binding-receipt:'));
  const actualStartActionLabel = assignmentPlan.status === 'ready' && assignmentPlan.data.assignments.some((assignment) => assignment.assignment_id !== null)
    ? '更正開始日並重排' : '確認／更正實際開始日';
  const currentBranch = timeline.status === 'ready' ? timeline.data.branch_type : branchType;
  const intakeOrderStatus = timeline.status === 'ready'
    ? timeline.data.lifecycle_status
    : detail.status === 'ready' ? detail.data.order_status : null;
  const currentStageCode: CoreStageCode | null = timeline.status === 'ready'
    ? timeline.data.current_core_stage_code
    : null;
  const suggestedGroup = showCompletion || ['deposit_settlement', 'client_settlement', 'staff_payout'].includes(currentStageCode ?? '')
    ? 'service' : terminalStatus ? 'intake' : WORK_GROUPS.find((group) => (group.stages as readonly string[]).includes(currentStageCode ?? ''))?.id ?? 'intake';
  const activeGroup = selectedGroup ?? suggestedGroup;
  useEffect(() => {
    if (timeline.status === 'ready') setVisitedGroups((previous) => previous.includes(activeGroup) ? previous : [...previous, activeGroup]);
  }, [timeline.status, activeGroup]);
  const groupDefinition = WORK_GROUPS.find((group) => group.id === activeGroup)!;
  const currentGroupNotices = [...blockers, ...warnings].filter(
    (notice) => (groupDefinition.stages as readonly string[]).includes(notice.stageCode),
  );
  const groupTitle = showCompletion && activeGroup === 'service' && !editingCompletedDates ? '服務完工' : groupDefinition.title;
  const openGroup = (group: WorkGroup) => {
    setVisitedGroups((previous) => Array.from(new Set([...previous, activeGroup, group])));
    // A direct click remains explicit even when it happens to match the current
    // suggestion. Only "回到目前待辦" returns to following the timeline.
    setSelectedGroup(group);
  };
  const openServiceBeforeRematch = () => requestLeave(() => {
    setMatchingView('candidates');
    setRematchCase(caseNo);
    openGroup('matching');
  });
  const navigationLocked = operationBusy || matchingSyncBusy || historicalRestart.status === 'applying' || caseOperation || addingCandidates
    || candidateAddState.busy || candidateContactState.busy || recommendationState.busy || multiBusy
    || serviceConfirmationState.busy || depositBusy;
  const previousHomeRequest = useRef(homeNavigationRequest);
  useEffect(() => {
    if (previousHomeRequest.current === homeNavigationRequest) return;
    previousHomeRequest.current = homeNavigationRequest;
    if (!navigationLocked) guardedClose();
  }, [homeNavigationRequest, navigationLocked, guardedClose]);
  const currentSummary = summary?.id === caseNo ? summary : undefined;
  const summaryReadError = detail.status === 'error' ? '讀取失敗' : '讀取中';
  const clientName = detail.status === 'ready' ? detail.data.client_name || '未登錄姓名'
    : currentSummary ? currentSummary.clientName || '未登錄姓名' : summaryReadError;
  const plannedStart = detail.status === 'ready' ? detail.data.start_date ?? '尚未設定'
    : currentSummary ? currentSummary.startDate ?? '尚未設定' : summaryReadError;
  const actualStart = detail.status === 'ready' ? detail.data.actual_start_date ?? '尚未確認'
    : currentSummary ? currentSummary.actualStartDate ?? '尚未確認' : summaryReadError;
  const openingDate = detail.status === 'ready' ? detail.data.actual_start_date ?? detail.data.start_date : null;
  const serviceQuotas = detail.status === 'ready' ? detail.data.service_day_quotas ?? [] : [];
  const quotaDays = serviceQuotas.reduce((sum, quota) => sum + quota.service_days, 0);
  const quotaHours = serviceQuotas.reduce((sum, quota) => sum + quota.service_days * Number(quota.daily_hours), 0);
  const quotaVolumeMismatch = detail.status === 'ready' && serviceQuotas.length > 0 && quotaDays !== detail.data.service_days;
  const mixedServiceHours = new Set(serviceQuotas.map(quota => Number(quota.daily_hours))).size > 1;
  const serviceVolume = detail.status === 'ready'
    ? quotaVolumeMismatch
      ? `目前 ${detail.data.service_days} 日 · 原約定分段 ${quotaDays} 日／${quotaHours} 小時（現行分段待核對）`
      : mixedServiceHours
        ? `${detail.data.service_days} 日 · 分段合計 ${quotaHours} 小時（${serviceQuotas.map(quota => `${quota.service_days}日×${Number(quota.daily_hours)}h`).join('＋')}）`
        : `${detail.data.service_days} 日 · 每日 ${detail.data.service_hours_per_day} 小時`
    : currentSummary ? currentSummary.serviceDays === null ? '待補服務天數' : `${currentSummary.serviceDays} 日` : summaryReadError;
  const assignedStaff = assignmentPlan.status === 'ready'
    ? assignmentPlan.data.assignments.length === 0
      ? historicalBinding
        ? boundStaff.length > 0 ? boundStaff.map(staff => staffIdentity.label(staff.staff_id, staff.staff_name)).join('、') : '月嫂待核對'
        : selectedStaff.status === 'ready' && selectedStaff.data.length > 0
          ? selectedStaff.data.map(staff => staffIdentity.label(staff.staff_id, staff.staff_name, staff.staff_union_no)).join('、')
          : selectedStaff.status === 'loading' ? '讀取月嫂人選中…'
            : selectedStaff.status === 'error' ? '月嫂人選暫時無法取得' : '尚未選定月嫂'
      : assignmentPlan.data.assignments.map(segment => staffIdentity.label(segment.staff_id, detail.status === 'ready' && (detail.data.staff_id === segment.staff_id || assignmentPlan.data.assignments.length === 1) ? detail.data.staff_name : undefined)).join('、')
    : assignmentPlan.status === 'loading' ? '讀取服務指派中…' : '正式指派暫時無法取得';
  const currentServiceSegments = assignmentPlan.status === 'ready' && assignmentPlan.data.case_no === caseNo
    ? assignmentPlan.data.assignments.filter(segment => segment.assignment_id !== null)
    : [];
  const autoOpenAttribution = timeline.status === 'ready'
    && currentBranch === 'normal' && !terminalStatus && !completedService
    && new Set(currentServiceSegments.filter(segment => segment.official_service_dates.length > 0)
      .map(segment => segment.staff_id)).size > 1;
  const attributionOpen = attributionOpenOverride ?? (openUpcomingStaffing || autoOpenAttribution);
  const attributionPanel = attributionOpen && currentServiceSegments.length > 0
    ? <OrderServiceAttributionPanel key={caseNo} caseNo={caseNo} segments={currentServiceSegments}
        schedulingVersion={assignmentPlan.status === 'ready' ? assignmentPlan.data.scheduling_version : undefined}
        defaultDayHours={detail.status === 'ready' && !mixedServiceHours && !quotaVolumeMismatch ? detail.data.service_hours_per_day ?? undefined : undefined}
        completed={completedService} upcomingOnly={!completedService && (intakeOrderStatus === '訂單成立' || openUpcomingStaffing)}
        onBusyChange={onOperationBusyChange} onSaved={() => {
          setAttributionOpenOverride(false);
          refreshSchedulingFacts();
        }} />
    : null;
  const historicalScheduledDays = historicalAccounting.status === 'ready'
    ? historicalAccounting.data.official_service_dates?.reduce((sum, item) => sum + item.service_dates.length, 0) ?? 0
    : 0;
  const historicalAttribution = currentBranch === 'historical'
    ? <div className="order-case-action-row">
        {historicalSaveMessage && <p role="status">{historicalSaveMessage}</p>}
        {historicalAccounting.status === 'ready'
          && ['歷史訂單－服務中', '歷史訂單－服務完成', '歷史訂單－帳務完成'].includes(historicalAccounting.data.lifecycle_status) && <>
        {historicalScheduledDays > 0 && <p role="status">已建立正式班表，共 {historicalScheduledDays} 個服務日。</p>}
        {historicalAccounting.data.accounting_pending?.includes('historical_attribution_actual_payout_evidence_missing') &&
          <p role="status">服務天數已更正，帳務待核對。請補齊原出款與核銷連結，再預覽帳務。</p>}
        <button type="button" disabled={navigationLocked || factsRefreshing}
          onClick={() => setAttributionOpenOverride(!attributionOpen)}>
          {attributionOpen ? '返回歷史服務摘要' : historicalScheduledDays > 0 && !historicalAccounting.data.schedule_period ? '查看正式班表'
            : historicalAccounting.data.lifecycle_status === '歷史訂單－服務完成' ? '更正排班與薪資'
            : historicalAccounting.data.assignments.length === 1 ? '轉換為多月嫂'
              : historicalAccounting.data.schedule_period ? '多月嫂排班' : '調整各月嫂服務天數'}
        </button>
        {attributionOpen && <HistoricalServiceAttributionPanel key={caseNo}
          facts={historicalAccounting.data} onBusyChange={onOperationBusyChange}
          onSaved={message => { setHistoricalSaveMessage(message); setAttributionOpenOverride(false); refreshSchedulingFacts(); }} />}
        </>}
      </div>
    : null;

  const historicalSection = branchType === 'historical' ? <section className="order-v2-drawer-section order-case-wide" aria-label="歷史服務資料">
    <h2>歷史服務資料</h2>
    <button type="button" aria-expanded={historicalOpen} disabled={navigationLocked}
      onClick={() => setHistoricalOpenCase(historicalOpen ? null : caseNo)}>
      {historicalOpen ? '收起歷史服務與帳務' : '查看歷史服務與帳務'}
    </button>
    {historicalOpen && <>
      <p>以下為匯入時保留的資料，不代表目前已確認的服務安排。</p>
      {(historicalEvidence.status === 'loading' || historicalAccounting.status === 'loading')
        && <p role="status">正在讀取歷史服務與帳務…</p>}
      {historicalEvidence.status === 'error' && <p role="alert">歷史服務資料暫時無法取得：{historicalEvidence.message}</p>}
      {historicalAccounting.status === 'error' && <p role="alert">歷史帳務資料暫時無法取得：{historicalAccounting.message}</p>}
      {historicalEvidence.status === 'ready' && <p>歷史服務期間：{evidencePeriod(historicalEvidence.data)}</p>}
      {historicalEvidence.status === 'ready' && <p>歷史記載月嫂：{historicalEvidence.data.paired_staff.map(
        staff => staffIdentity.label(staff.staff_id, staff.staff_name)).join('、') || '未登錄'}</p>}
      {historicalAccounting.status === 'ready' && <p>歷史約定天數：{historicalAccounting.data.contracted_service_days} 日；月嫂：{
        historicalAccounting.data.assignments.map(item => staffIdentity.label(item.staff_id, item.staff_name)).join('、') || '未登錄'}</p>}
      {historicalAttribution}
    </>}
  </section> : null;

  const officeScheduleStaff = currentBranch === 'normal' && !historicalBinding
    && intakeOrderStatus === '訂單成立'
    && assignmentPlan.status === 'ready' && assignmentPlan.data.assignments.every(segment => segment.official_service_dates.length === 0)
    ? assignmentPlan.data.assignments.length > 0
      ? assignmentPlan.data.assignments.map(segment => ({
          staff_id: segment.staff_id,
          staff_name: staffIdentity.label(segment.staff_id, detail.status === 'ready' && detail.data.staff_id === segment.staff_id ? detail.data.staff_name : undefined),
        }))
      : selectedStaff.status === 'ready' ? selectedStaff.data.map(staff => ({
          staff_id: staff.staff_id, staff_name: staffIdentity.label(staff.staff_id, staff.staff_name, staff.staff_union_no),
        })) : []
    : [];

  const hasOfficialSchedule = assignmentPlan.status === 'ready'
    && assignmentPlan.data.assignments.some(segment => segment.official_service_dates.length > 0);
  const todayTaipeiDate = taipeiDate();
  const actualStartReached = detail.status === 'ready'
    && detail.data.actual_start_date !== null
    && detail.data.actual_start_date <= todayTaipeiDate;
  const actualServiceRecorded = hasActualServiceRecord(
    detail.status === 'ready' ? detail.data : null,
    assignmentPlan.status === 'ready' && assignmentPlan.data.service_started === true,
    todayTaipeiDate,
  );
  const canStartHandover = assignmentPlan.status === 'ready'
    && currentServiceSegments.length > 0
    && (assignmentPlan.data.service_started || actualStartReached);
  const canReplaceBeforeService = currentBranch === 'normal' && !terminalStatus && !completedService
    && intakeOrderStatus !== null && intakeOrderStatus !== '服務中';
  const editingOfficialSchedule = activeGroup === 'service' && hasOfficialSchedule
    && !completedService && attributionPanel !== null;
  const canChangeActualStart = !terminalStatus && currentBranch !== 'cancelled'
    && (currentBranch === 'historical' || (assignmentPlan.status === 'ready' && assignmentPlan.data.assignments.length > 0));
  const serviceDateWorkspace = <>
    <h3 className="order-case-service-title" hidden={editingOfficialSchedule}>{historicalArrangementPending ? '設定班表'
      : completedService || hasOfficialSchedule ? '現行服務日期' : '設定服務日期'}</h3>
    <OrderServiceDatesPanel
      caseNo={caseNo}
      completedCorrection={completedService}
      adjustmentOnly={editingOfficialSchedule}
      plannedDateReconfirmation={terms.status === 'ready' && terms.data.matching_plan_sync?.requires_date_reconfirmation === true}
      coordinatedStart={currentBranch === 'normal' && !historicalBinding}
      officeScheduleStaff={officeScheduleStaff}
      onArrangementPendingChange={setHistoricalArrangementPending}
      onBoundStaffChange={setBoundStaff}
      calculationRevision={serviceDatesCalculationRevision}
      projectionRevision={refreshRevision}
      currentAssignmentPlan={assignmentPlan.status === 'ready' ? assignmentPlan.data : null}
      onBusyChange={onOperationBusyChange}
      onObserved={refreshSchedulingFacts}
    />
  </>;

  return (
    <div className="order-case-page" role="region" aria-label={`案件 ${caseNo}`}>
      <header className="order-case-header">
        <button type="button" className="order-case-back" disabled={navigationLocked} onClick={guardedClose}>← 返回待辦看板</button>
        <div className="order-case-heading-row">
          <h1 ref={pageHeadingRef} tabIndex={-1}>案件處理</h1>
          <div className="order-case-header-actions">
            <span className="order-case-lifecycle">{intakeOrderStatus ?? '讀取案件中'}</span>
            <button type="button" disabled={navigationLocked} onClick={() => requestLeave(() => {
              window.location.hash = `#clients?tab=applications&source_case=${encodeURIComponent(caseNo)}`;
            })}>以此案資料建立非市民新案</button>
            {timeline.status === 'ready' && currentBranch !== 'cancelled' && !terminalStatus &&
              <button ref={headerActionRef} type="button" className="order-v2-danger" disabled={navigationLocked || factsRefreshing} onClick={() => setOperation('cancellation')}>取消訂單</button>}
            {timeline.status === 'ready' && (currentBranch === 'historical' || currentBranch === 'cancelled') &&
              <button type="button" disabled={navigationLocked || factsRefreshing} onClick={() => setOperation('historical-unserved')}>更正歷史零服務</button>}
          </div>
        </div>
        <p className="order-case-purpose">依目前進度接續工作；需要的訂單與服務資料會顯示在各辦理事項中。</p>
      </header>
      <OrderWorkbenchV2OwnerContext
        caseNo={caseNo}
        revision={refreshRevision}
        disabled={navigationLocked}
        completedService={completedService}
        summary={{
          fields: <>
            <span><small>案件編號</small>{caseNo}</span>
            <span><small>客戶</small>{clientName}</span>
            <span><small>約定服務開始日</small>{plannedStart}</span>
            <span><small>實際開始</small>{actualStart}</span>
            <span><small>{establishedUnserved ? '實際服務量' : '服務量'}</small>{establishedUnserved ? '0 日 · 0 小時' : serviceVolume}</span>
            <span><small>服務月嫂</small>{assignedStaff}</span>
            {historicalOpen && historicalEvidence.status === 'ready' && <span><small>歷史匯入期間</small>{evidencePeriod(historicalEvidence.data)}</span>}
          </>,
          actions: <>
            {!showCompletion && <a aria-disabled={navigationLocked || undefined} onClick={(event) => { if (navigationLocked) event.preventDefault(); }} href={`#finance?tab=client-receipts&case_no=${encodeURIComponent(caseNo)}&from=workbench`}>查看本案帳務 →</a>}
            <a className="order-case-profile-link" aria-disabled={navigationLocked || undefined} onClick={(event) => { if (navigationLocked) event.preventDefault(); }} href={`#clients?case=${encodeURIComponent(caseNo)}&from=workbench`}>編輯客戶與訂單資料 →</a>
          </>,
        }}
      />
      {timeline.status === 'ready' && <LineScopedNotificationStatus caseNo={caseNo} revision={refreshRevision} />}
      {timeline.status === 'ready' && activeGroup === 'service' && currentBranch !== 'historical' && !terminalStatus && <>
        {openingDate && openingDate >= taipeiDate() && /^\d{4}-\d{2}-\d{2}$/.test(openingDate)
          && <OpeningGreetingGroupCheck caseNo={caseNo} revision={refreshRevision} />}
        <LineScopedNotificationStatus source="order_service_start_greeting" sourceIdentity={caseNo} revision={refreshRevision} />
      </>}
      {terms.status === 'ready' && terms.data.case_no === caseNo && <MatchingPlanSyncNotice key={caseNo}
        caseNo={caseNo} orderVersion={terms.data.order_version} sync={terms.data.matching_plan_sync}
        applyResult={matchingSyncResult?.caseNo === caseNo && matchingSyncResult.result.plan_id === terms.data.matching_plan_sync?.plan_id && matchingSyncResult.result.plan_version === terms.data.matching_plan_sync?.plan_version ? matchingSyncResult.result : null}
        disabled={navigationLocked || factsRefreshing || candidateAddState.dirty || recommendationState.dirty || serviceConfirmationState.dirty}
        onBusyChange={setMatchingSyncBusy}
        onRefreshed={(observed, result) => { setTerms({status:'ready', data:observed}); setMatchingSyncResult({caseNo, result}); refreshFacts(); }}
        onOpenServiceDates={() => requestLeave(() => openGroup('service'))}
        onOpenIntake={() => requestLeave(() => openGroup('intake'))}
        onOpenContracts={() => requestLeave(() => openGroup('contracts'))}
        onOpenMatching={() => requestLeave(() => openGroup('recommendation'))} />}
      {factsRefreshing && <p role="status" className="order-case-read-status">正在更新案件資料…</p>}
      {timeline.status === 'error' && <div role="alert" className="order-v2-drawer-error">案件進度暫時無法取得，請稍後重新整理。</div>}
      {establishedUnserved ? <section className="order-v2-drawer-section" aria-label="零服務終止帳務">
        <h2>零服務終止帳務</h2>
        {pendingTerminationSettlement.length === 0 ? <p>客戶與月嫂款項均無待辦。</p> :
          <div className="order-case-action-row">
            {pendingTerminationSettlement.map(stage => <a key={stage.code}
              aria-disabled={navigationLocked || factsRefreshing || undefined}
              onClick={event => { if (navigationLocked || factsRefreshing) event.preventDefault(); }}
              href={`#finance?tab=case-accounting&case_no=${encodeURIComponent(caseNo)}&from=workbench&focus=${stage.code}`}>
              {stage.code === 'client_settlement' ? '辦理客戶退款或補收' : '辦理月嫂款項更正與結算'} →
            </a>)}
          </div>}
      </section> : <div className="order-case-workspace">
        <aside className="order-case-stepper" aria-label="案件辦理事項">
          <h2>辦理事項</h2><p>依目前進度開啟工作，也可切換其他事項。</p>
          <ol>
            {WORK_GROUPS.map((group, index) => (
              <li key={group.id}>
                <button type="button" disabled={navigationLocked} className={group.id === activeGroup ? 'selected' : ''} aria-current={group.id === activeGroup ? 'page' : undefined} onClick={() => openGroup(group.id)}>
                  <span className="order-case-step-number">{index + 1}</span>
                  <span><strong>{showCompletion && group.id === 'service' ? '服務完工' : group.title}</strong>{timeline.status === 'ready' && <small>{workGroupStatus(timeline.data.core_stages.filter((stage) => (group.stages as readonly string[]).includes(stage.code)))}</small>}</span>
                </button>
              </li>
            ))}
          </ol>
        </aside>
        <div className="order-case-task-body">
          <div className="order-case-work-heading"><div><p className="order-case-eyebrow">{terminalStatus ? '案件紀錄' : activeGroup === suggestedGroup ? '目前待辦' : '其他辦理事項'}</p><h2>{groupTitle}</h2>{activeGroup !== 'intake' && !showCompletion && groupDefinition.description && <p>{groupDefinition.description}</p>}</div>
            {activeGroup !== suggestedGroup && <button type="button" disabled={navigationLocked} onClick={() => setSelectedGroup(null)}>{showCompletion ? '返回服務完工' : '回到目前待辦'}</button>}
          </div>
          {showCompletion && activeGroup !== 'service' && <section className="order-case-review-note" aria-label="完工案件操作說明">
            <p role="status">本案服務已完成，「{groupDefinition.title}」已結束，不能從此重新辦理。</p>
            <p>請使用上方「查看相關資料與通知紀錄」查閱既有紀錄。</p>
          </section>}
          {!terminalStatus && (activeGroup === 'service' || visitedGroups.includes('service')) && <div hidden={activeGroup !== 'service'} className="service-arrangement-deposit-slot"><fieldset disabled={operationBusy || factsRefreshing}>
            <ServiceArrangementDepositGate caseNo={caseNo} revision={refreshRevision} onCommitted={refreshSchedulingFacts} onBusyChange={setDepositBusy} />
          </fieldset></div>}
          {activeGroup === 'intake' && <>
            {branchType === 'historical' && currentBranch !== 'cancelled' && intakeOrderStatus !== null && <OrderIntakeRepairPanel caseNo={caseNo} orderStatus={intakeOrderStatus} onChanged={refreshFacts} summaryHref={`#clients?case=${encodeURIComponent(caseNo)}&field=intake&from=workbench`} />}
          </>}
        {currentBranch === 'normal' && workbenchScope === 'in_progress' && !terminalStatus && (
          <section className={`order-v2-drawer-current-task${activeGroup === 'contracts' ? ' contract-workspace' : ''}`} aria-label="案件工作內容">
            {currentGroupNotices.map((notice) => <p className="order-case-review-note" key={notice.key} role="status">{notice.key !== 'intake_validation:orders_terms_missing' && <><strong>{notice.stage}</strong>：</>}{notice.message}</p>)}
            {activeGroup === 'matching' && matchingView === 'candidates' && rematchCase === caseNo && <OrderServiceBeforeRematch
              key={caseNo}
              caseNo={caseNo}
              onClose={() => setRematchCase(null)}
              onBusyChange={onOperationBusyChange}
              onObserved={async (receipt) => {
                const pool = await candidateContactPoolClient.query(caseNo);
                if (pool.case_no !== caseNo) throw new Error('候選池回讀與案件不符。');
                setRematchCase(null);
                setRematchNotice(receipt);
                setFocusedCandidateId(undefined);
                setRecommendedCandidateId(undefined);
                refreshSchedulingFacts();
              }}
            />}
            <fieldset disabled={operationBusy || matchingSyncBusy}>
              {(activeGroup === 'intake' || visitedGroups.includes('intake')) && <div hidden={activeGroup !== 'intake'}>
              {intakeOrderStatus !== null && (
                <OrderIntakeRepairPanel
                  caseNo={caseNo}
                  orderStatus={intakeOrderStatus}
                  onChanged={refreshFacts}
                  remainingServiceIssues={blockers.filter((notice) => notice.stageCode === 'intake_validation').map((notice) => notice.message)}
                  repairServiceTime={terms.status !== 'loading'}
                  summaryHref={`#clients?case=${encodeURIComponent(caseNo)}&field=intake&from=workbench`}
                />
              )}
              </div>}
              {(activeGroup === 'matching' || visitedGroups.includes('matching')) && <div hidden={activeGroup !== 'matching'}>
                <nav className="order-case-subnav" aria-label="尋找月嫂方式">
                  <button type="button" aria-pressed={matchingView === 'candidates'} disabled={navigationLocked} onClick={() => requestLeave(()=>setMatchingView('candidates'))}>候選月嫂</button>
                  <button type="button" aria-pressed={matchingView === 'multi'} disabled={navigationLocked} onClick={() => requestLeave(() => { setMultiOpened(true); setMatchingView('multi'); })}>多月嫂分段</button>
                </nav>
                <div hidden={matchingView !== 'candidates'}>
                 {activeGroup === 'matching' && rematchNotice?.case_no === caseNo && <p role="status" className="order-v2-notice">
                   已開放重新媒合，可新增候選月嫂。
                   {rematchNotice.file_cleanup === 'pending' && '原簽回檔案待清除。'}
                   {rematchNotice.file_cleanup === 'failed' && '原簽回檔案清除失敗，請管理員核對受控儲存。'}
                 </p>}
                <OrderCandidateContactStatusPanel caseNo={caseNo} revision={refreshRevision + candidatePoolRevision} onObserved={() => { setSelectedGroup('matching'); refreshMatchingTimeline(); }}
                  presentation="workbench" visible={activeGroup === 'matching' && matchingView === 'candidates'} focusedCandidateId={focusedCandidateId} onEditStateChange={setCandidateContactState} onAddCandidates={() => setAddingCandidates(true)}
                  onOpenCustomerConfirmation={id => { setRecommendedCandidateId(id); openGroup('recommendation'); }} />
                {addingCandidates && <CandidateInquiryDialog title="新增候選月嫂" wide busy={candidateAddState.busy}
                  onClose={() => { requestLeave(() => setAddingCandidates(false)); }}>
                  <div className="candidate-inquiry-dialog-content">
                    <OrderCandidateQueryPanel caseNo={caseNo} presentation="workbench" includeMultiCaregiver={false} onEditStateChange={setCandidateAddState}
                      onPoolReadback={ids => { setFocusedCandidateId(ids?.[0]); setCandidatePoolRevision(value => value + 1); refreshMatchingTimeline(); }} />
                  </div>
                </CandidateInquiryDialog>}
                </div>
                {multiOpened && <div hidden={matchingView !== 'multi'}>
                  <h3>多月嫂分段</h3>
                  <p>指定 2–4 位月嫂，查詢可銜接的服務日期。採用組合後會建立正式推薦方案，再接續各段意願與客戶確認。</p>
                  {datesPending && <p role="status">開始日與服務日期尚未確認。請到「確認服務日期與排班」的「設定服務日期」完成確認，再規劃分段。</p>}
                  <fieldset disabled={multiBusy || datesPending} aria-label="分段媒合篩選條件"><legend>媒合篩選條件</legend>
                    {([
                      ['region', '服務地區'], ['cooking', '下廚料理'],
                      ['preferred_service_days', '服務方式'], ['daily_service_hours', '每日服務時數'],
                    ] as const).map(([key, label]) => <label key={key}><input type="checkbox" checked={multiFilters[key]}
                      onChange={() => setMultiFilters(value => ({ ...value, [key]: !value[key] }))} />{label}</label>)}
                  </fieldset>
                  <fieldset disabled={datesPending}>
                    <OrderMultiCaregiverPlanPanel caseNo={caseNo} filters={multiFilters} onBusyChange={setMultiBusy}
                      onObserved={() => { refreshFacts(); openGroup('recommendation'); }} />
                  </fieldset>
                </div>}
              </div>}
              {(activeGroup === 'recommendation' || visitedGroups.includes('recommendation')) && <div hidden={activeGroup !== 'recommendation'}>
                {datesPending && <p role="status">開始日與服務日期尚未確認。請到「確認服務日期與排班」的「設定服務日期」確認新日期，再回到這裡辦理推薦。</p>}
                <fieldset disabled={datesPending}>
                <OrderFormalRecommendationPanel
                  caseNo={caseNo}
                  revision={refreshRevision}
                  assignmentExists={assignmentPlan.status === 'ready' && assignmentPlan.data.assignments.length > 0}
                  actualServiceRecorded={actualServiceRecorded}
                  initialCandidateId={recommendedCandidateId}
                  onOpenCandidates={() => openGroup('matching')}
                  onEditStateChange={setRecommendationState}
                  onObserved={refreshSchedulingFacts}
                  onOpenServiceDates={() => openGroup('service')}
                />
                </fieldset>
              </div>}
              {(activeGroup === 'contracts' || visitedGroups.includes('contracts')) && <div hidden={activeGroup !== 'contracts'}>
                <ContractExternalSigningActions caseNo={caseNo} revision={refreshRevision} matchingPlanBlocked={matchingSyncBusy || terms.status === 'loading' || (terms.status === 'ready' && matchingPlanNeedsAttention(terms.data.matching_plan_sync))} onCommitted={() => { setSelectedGroup('contracts'); refreshFacts(); }} onOpenServiceDates={() => openGroup('service')} onOpenRecommendation={canReplaceBeforeService ? openServiceBeforeRematch : undefined} />
              </div>}
              {(activeGroup === 'service' || visitedGroups.includes('service')) && <div hidden={activeGroup !== 'service'}>
                {serviceDateWorkspace}
                {!historicalArrangementPending && <>
                  {datesPending && <p role="status">請先完成上方服務日期的儲存或回讀。</p>}
                  <fieldset hidden={editingOfficialSchedule} disabled={datesPending}>
                    <OrderAssignmentPlanPanel caseNo={caseNo} revision={refreshRevision} historicalBinding={historicalBinding}
                      showScheduleActions={false} onObserved={refreshSchedulingFacts} onEditStateChange={setServiceConfirmationState} />
                  </fieldset>
                </>}

              </div>}
            </fieldset>
          </section>
        )}
        {showCompletion && timeline.status === 'ready' && <section hidden={activeGroup !== 'service'} className="order-v2-drawer-section order-case-completion" aria-label="服務完工摘要">
          <div className="service-arrangement-status-notice ready"><h3>服務已完成</h3><p>服務履約已完成，收付款與結算可至帳務中心查閱。</p></div>
          {editingCompletedDates ? serviceDateWorkspace : <>
          <dl className="order-case-completion-facts">
            <div><dt>服務期間</dt><dd>{detail.status === 'ready' ? `${detail.data.actual_start_date ?? '尚未記錄開始日'} ～ ${detail.data.actual_end_date ?? '尚未記錄結束日'}` : summaryReadError}</dd></div>
            <div><dt>服務月嫂</dt><dd>{assignedStaff}</dd></div>
            <div><dt>實際完成時間</dt><dd>{completionStage?.occurred_at ? new Intl.DateTimeFormat('zh-TW', { timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }).format(new Date(completionStage.occurred_at)) : '未保留完工時間'}</dd></div>
            <div><dt>完工狀態</dt><dd>服務已完成</dd></div>
          </dl>
          <div className="order-case-completion-finance" aria-label="結算摘要">
            {(['client_settlement', 'staff_payout'] as const).map(code => {
              const stage = timeline.data.core_stages.find(item => item.code === code);
              return <p key={code}><span>{code === 'client_settlement' ? '客戶款項' : '月嫂款項'}</span><strong>{stage ? coreStageSubstatusLabel(stage.substatus_code) : '結算狀態暫時無法取得'}</strong></p>;
            })}
          </div>
          </>}
          <div className="order-case-action-row"><a aria-disabled={navigationLocked || undefined} onClick={(event) => { if (navigationLocked) event.preventDefault(); }} href={`#finance?tab=client-receipts&case_no=${encodeURIComponent(caseNo)}&from=workbench`}>查看本案帳務 →</a>{completedService && <button type="button" disabled={navigationLocked || factsRefreshing} onClick={() => {
            setEditingCompletedDates(current => !current);
          }}>{editingCompletedDates ? '返回完工摘要' : '更正完工服務日期'}</button>}
            {completedService && !editingCompletedDates && currentServiceSegments.length > 0 &&
              <button type="button" disabled={navigationLocked} onClick={() => setAttributionOpenOverride(!attributionPanel)}>
                {attributionPanel ? '返回完工摘要' : '多月嫂排班'}
              </button>}
          </div>
          {completedService && !editingCompletedDates && attributionPanel}
          {completedService && !editingCompletedDates && currentBranch === 'normal' && currentServiceSegments.length > 0 &&
            <OrderAttributionFundingReview key={caseNo} caseNo={caseNo} revision={refreshRevision} onSaved={refreshFacts} />}
        </section>}
        {currentBranch === 'historical' && (intakeOrderStatus === '歷史訂單－未服務' || intakeOrderStatus === '歷史訂單－服務中') && (
          <section  className={`order-v2-drawer-current-task${activeGroup === 'contracts' ? ' contract-workspace' : ''}`} aria-label="歷史訂單精算天數重啟">
            <header>
              <span>歷史案件操作</span>
              <div>
                <h3>重啟精算天數</h3>
                <p>先退出歷史分支並回到「訂單成立」；成功後即可沿用正式日期精算、媒合與排班流程。</p>
              </div>
            </header>
            <fieldset disabled={operationBusy || factsRefreshing}>
              <button
                type="button"
                className="btn-secondary-action"
                data-control-id="orders.intake-repair.historical-restart"
                disabled={historicalRestart.status === 'applying'}
                onClick={() => void restartHistoricalOrderIntoNormalFlow()}
              >
                {historicalRestart.status === 'applying' ? '正在檢查並重啟…' : '前往重啟正常流程'}
              </button>
            </fieldset>
          </section>
        )}

          {(activeGroup === 'service' || visitedGroups.includes('service')) && <div hidden={activeGroup !== 'service'}>
            {historicalSection}
            {!completedService && <section className="order-v2-drawer-section service-arrangement-related-actions" aria-label="服務安排相關操作">
              {canChangeActualStart && <p>開始日有變動時，請先核對各段排班的調整結果。</p>}
              <div className="order-case-action-row">
                {currentBranch === 'normal' && !terminalStatus && hasOfficialSchedule &&
                  <button type="button" disabled={navigationLocked} onClick={() => setAttributionOpenOverride(!attributionPanel)}>
                    {attributionPanel ? '返回服務安排' : '多月嫂排班'}
                  </button>}
                {canChangeActualStart && operation !== 'actual-start' && <button type="button" disabled={navigationLocked || factsRefreshing} onClick={() => setOperation('actual-start')}>{actualStartActionLabel}</button>}
                {currentBranch === 'cancelled' && <button type="button" disabled={navigationLocked || factsRefreshing} onClick={() => setOperation('cancellation')}>補登取消服務事實</button>}
              </div>
              {operationBusy && <p role="status">{operation === 'actual-start'
                ? '操作結果或正式回讀尚未確認，請依下方指引處理。'
                : '操作結果或正式回讀尚未確認，暫時不能關閉或切換操作。'}</p>}
              {canChangeActualStart && operation === 'actual-start' && <OrderActualStartPanel key={caseNo} caseNo={caseNo} autoLoad onObserved={(actualStartOperation) => {
                openGroup('service');
                if (actualStartOperation === 'date_only') {
                  setServiceDatesCalculationRevision((revision) => revision + 1);
                  setRefreshRevision((revision) => revision + 1);
                  onObserved?.('actual-start-date');
                } else {
                  refreshSchedulingFacts();
                }
              }} onBusyChange={onOperationBusyChange} onLeavePending={() => requestLeave(() => onClose('unconfirmed-operation'))} onOpenServiceDates={() => openGroup('service')} />}
              {!showCompletion && <OrderAutomaticCompletionStatus caseNo={caseNo} revision={refreshRevision} onObserved={refreshSchedulingFacts} />}
              {currentBranch === 'normal' && !terminalStatus && assignmentPlan.status === 'ready' && <>
                {(hasOfficialSchedule || assignmentPlan.data.service_started) && <>
                  {attributionPanel}
                  {currentServiceSegments.length > 0 &&
                    <OrderAttributionFundingReview key={`funding:${caseNo}`} caseNo={caseNo} revision={refreshRevision} onSaved={refreshFacts} />}
                  {canStartHandover && <details className="order-case-action-row">
                    <summary>服務中換人</summary>
                    <div className="order-case-action-row">
                      {currentServiceSegments.map(segment => <a key={segment.assignment_id}
                        aria-disabled={navigationLocked || factsRefreshing || undefined}
                        onClick={event => { if (navigationLocked || factsRefreshing) event.preventDefault(); }}
                        href={serviceHandoverHref(caseNo, segment.assignment_id ?? undefined)}>
                        服務中換人 · {staffIdentity.label(segment.staff_id)} · {segment.assigned_start_date} ～ {segment.assigned_end_date} →
                      </a>)}
                    </div>
                  </details>}
                </>}
              </>}
               {canReplaceBeforeService && <button type="button" disabled={navigationLocked || factsRefreshing} onClick={openServiceBeforeRematch}>服務前更換月嫂 →</button>}

            </section>}
          </div>}
          {terminalStatus && !showCompletion && <section className="order-v2-drawer-section"><h2>案件處理紀錄</h2><p>此案件目前為「{intakeOrderStatus}」，可切換辦理事項查閱既有資料與紀錄。</p></section>}
          {currentBranch === 'historical' && currentHistoricalOwner && <section className="order-v2-drawer-section"><h2>歷史案件目前進度</h2><p>{currentHistoricalOwner.label}：{coreStageSubstatusLabel(currentHistoricalOwner.substatus_code)}</p></section>}
          {historicalRestart.message && <p role={historicalRestart.status === 'error' ? 'alert' : 'status'}>{historicalRestart.message}</p>}
        </div>
      </div>}
      <dialog ref={operationDialogRef} className="order-case-operation-dialog" aria-labelledby="order-case-operation-title" onCancel={(event) => {
        event.preventDefault();
        if (!operationBusyRef.current && !leavePending) requestLeave(() => setOperation(null));
      }}>
        <header className="order-case-dialog-heading"><h2 id="order-case-operation-title">{operation === 'historical-unserved' ? '更正歷史零服務' : currentBranch === 'cancelled' ? '補登取消服務事實' : '取消訂單'}</h2>
          <button type="button" disabled={operationBusy} onClick={() => requestLeave(() => setOperation(null))}>返回案件處理</button>
        </header>
        {operationBusy && <p role="status">操作結果或正式回讀尚未確認，請先完成確認再返回案件。</p>}
        {caseOperation && <OrderCancellationPanel key={`${caseNo}:${operation}`} caseNo={caseNo} hideCancellationHeading historicalUnservedCorrection={operation === 'historical-unserved'} onObserved={refreshSchedulingFacts} onBusyChange={onOperationBusyChange} />}
      </dialog>
    </div>
  );
};

export default OrderWorkbenchV2Drawer;
