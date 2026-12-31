/**
 * File: order_core_stage_projection_adapter.ts
 * Description: 將正式十三核心階段 response 映射為 Beta 唯讀工作台模型，並驗證 query/result 一致性。
 */
import type { OrderCoreStageProjectionQueryParams } from '../../api/orders/order_core_stage_projection_client';
import {
  substatusCodesForStage,
  type CoreStageBranchType,
  type CoreStageCode,
  type CoreStageCounts,
  type CoreStageProjection,
  type CoreStageSubstatusCode,
  type HistoricalLifecycleCounts,
  type HistoricalLifecycleFacet,
  type OrderCoreStageTimeline,
  type OrderCoreStageTimelinePage,
} from '../../api/orders/order_core_stage_projection_schemas';

export const ORDER_CORE_STAGE_PROJECTION_UNAVAILABLE =
  '正式十三階段查詢失敗；此頁不會改用舊投影或前端推導。';

export interface CoreStageDefinition {
  ordinal: number;
  code: CoreStageCode;
  shortLabel: string;
  label: string;
  ownerLabel: string;
}

export const CORE_STAGE_DEFINITIONS: readonly CoreStageDefinition[] = [
  { ordinal: 1, code: 'intake_validation', shortLabel: '進件', label: '進件與資料完整性驗證', ownerLabel: 'Case Import / Orders' },
  { ordinal: 2, code: 'matching_pool', shortLabel: '候選池', label: '建立候選月嫂池', ownerLabel: 'Assignments / Scheduling' },
  { ordinal: 3, code: 'caregiver_line_delivery', shortLabel: '詢問月嫂', label: '詢問月嫂接案意願', ownerLabel: 'Assignments / LINE Delivery' },
  { ordinal: 4, code: 'caregiver_willingness_reply', shortLabel: '等待回覆', label: '等待月嫂意願回覆', ownerLabel: 'Assignments / LINE' },
  { ordinal: 5, code: 'formal_recommendation', shortLabel: '客戶確認', label: '推薦月嫂給客戶確認', ownerLabel: 'Assignments / Customer Decision' },
  { ordinal: 6, code: 'external_signing_dispatch', shortLabel: '送外簽', label: '建立契約並送交外部簽署平台', ownerLabel: 'Contract Signing' },
  { ordinal: 7, code: 'external_signing_completion', shortLabel: '簽署完成', label: '雙方外部簽署完成', ownerLabel: 'Contract Signing / Orders' },
  { ordinal: 8, code: 'deposit_settlement', shortLabel: '定金', label: '客戶定金核銷', ownerLabel: 'Client Finance' },
  { ordinal: 9, code: 'confirmed_service_dates', shortLabel: '待服務', label: '服務日期確認', ownerLabel: 'Orders / Scheduling' },
  { ordinal: 10, code: 'formal_service', shortLabel: '服務中', label: '排班與服務履約', ownerLabel: 'Scheduling / Orders' },
  { ordinal: 11, code: 'service_completion', shortLabel: '完工', label: '完工／服務完成確認', ownerLabel: 'Orders' },
  { ordinal: 12, code: 'client_settlement', shortLabel: '客戶結算', label: '客戶端結算', ownerLabel: 'Client Finance' },
  { ordinal: 13, code: 'staff_payout', shortLabel: '月嫂結算', label: '月嫂端結算', ownerLabel: 'Staff Payables' },
];

const SUBSTATUS_LABELS: Readonly<Record<CoreStageSubstatusCode, string>> = {
  intake_pending: '待進件', intake_in_progress: '進件處理中', intake_blocked: '進件阻塞', data_complete: '資料完整', intake_unavailable: '進件資料不可用',
  candidate_pool_pending: '待建候選池', candidate_pool_building: '候選池建立中', candidate_pool_blocked: '候選池阻塞', candidate_pool_ready: '候選池完成', candidate_pool_unavailable: '候選池不可用',
  contact_pending: '待詢問', contact_in_progress: '詢問送出中', contact_blocked: '詢問阻塞', contact_completed: '已完成詢問', contact_unavailable: '詢問資料不可用',
  reply_pending: '待回覆', reply_partial: '部分回覆', reply_blocked: '回覆阻塞', reply_complete: '回覆完成', reply_unavailable: '回覆資料不可用',
  recommendation_pending: '待推薦', recommendation_in_progress: '推薦處理中', recommendation_blocked: '推薦阻塞', recommendation_completed: '已完成推薦', recommendation_unavailable: '推薦資料不可用',
  external_dispatch_pending: '待建立並送交契約', external_dispatch_preparing: '契約準備中', external_dispatch_blocked: '外部交接阻塞', external_dispatch_completed: '已送交外部平台', external_dispatch_unavailable: '外部交接不可用',
  external_signing_pending: '待送交外部平台', external_signing_in_progress: '等待雙方完成簽署', external_signing_blocked: '外部簽署阻塞', external_signing_completed: '最終簽署 PDF 已驗收', external_signing_unavailable: '外部簽署不可用',
  deposit_pending: '待定金', deposit_in_progress: '定金核銷中', deposit_blocked: '等待訂金入帳', deposit_settled: '定金已核銷', deposit_unpaid_override: '定金未付，已人工放行', deposit_unavailable: '定金資料不可用',
  date_confirmation_pending: '待日期確認', date_confirmation_in_progress: '日期確認中', date_confirmation_blocked: '日期確認阻塞', date_confirmed: '日期已確認', date_confirmation_unavailable: '日期未確認',
  waiting_to_start: '待開工', service_in_progress: '服務進行中', service_blocked: '服務阻塞', service_period_completed: '服務期間已完成', service_schedule_unavailable: '尚未取得排班資料',
  completion_pending: '待完工確認', completion_in_progress: '完工確認中', completion_blocked: '完工確認阻塞', completion_confirmed: '已確認完工', completion_record_missing: '完工紀錄缺漏',
  client_settlement_pending: '待客戶結算', client_settlement_in_progress: '客戶結算中', client_balance_open: '客戶款項未結', client_refund_pending: '客戶退款待出款', client_settled: '客戶已結清', client_settlement_unavailable: '客戶結算不可用',
  staff_settlement_pending: '待月嫂結算', staff_settlement_in_progress: '月嫂結算中', staff_payable_open: '月嫂應付款未結', staff_settled: '月嫂已結清', staff_settlement_unavailable: '月嫂結算不可用',
};

const BRANCH_LABELS: Readonly<Record<CoreStageBranchType, string>> = {
  normal: '正常訂單',
  historical: '歷史訂單',
  cancelled: '取消訂單',
};

export const HISTORICAL_LIFECYCLE_LABELS: Readonly<Record<HistoricalLifecycleFacet, string>> = {
  unserved: '未服務',
  in_service: '服務中',
  service_completed: '服務完成',
  accounting_completed: '帳務完成',
};

const HISTORICAL_LIFECYCLE_STATUS: Readonly<Record<HistoricalLifecycleFacet, string>> = {
  unserved: '歷史訂單－未服務',
  in_service: '歷史訂單－服務中',
  service_completed: '歷史訂單－服務完成',
  accounting_completed: '歷史訂單－帳務完成',
};

export class OrderCoreStageProjectionAdapterError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'OrderCoreStageProjectionAdapterError';
  }
}

export interface CoreStageNoticeViewModel {
  id: string;
  stageLabel: string;
  message: string;
}

export interface CoreStageCaseViewModel {
  id: string;
  lifecycleStatus: string;
  branchType: CoreStageBranchType;
  branchLabel: string;
  baseRevision: number;
  currentStage: CoreStageProjection | null;
  historicalCurrentOwnerStage: CoreStageProjection | null;
  statusLabel: string;
  clientSettlementLabel: string;
  staffSettlementLabel: string;
  blockers: readonly CoreStageNoticeViewModel[];
  warnings: readonly CoreStageNoticeViewModel[];
  sourceProjectionDigest: string;
}

export interface CoreStageSubstatusOptionViewModel {
  code: CoreStageSubstatusCode;
  label: string;
  count: number;
}

export interface OrderCoreStageWorkbenchViewModel {
  items: readonly CoreStageCaseViewModel[];
  stageCounts: CoreStageCounts;
  substatusOptions: readonly CoreStageSubstatusOptionViewModel[];
  historicalLifecycleCounts: HistoricalLifecycleCounts;
  nextCursor: string | null;
  etag: string;
}

export function coreStageDefinition(code: CoreStageCode): CoreStageDefinition {
  const definition = CORE_STAGE_DEFINITIONS.find((item) => item.code === code);
  if (!definition) throw new OrderCoreStageProjectionAdapterError(`未知核心階段：${code}`);
  return definition;
}

export function coreStageSubstatusLabel(code: CoreStageSubstatusCode): string {
  return SUBSTATUS_LABELS[code];
}

export function coreStageBranchLabel(branch: CoreStageBranchType): string {
  return BRANCH_LABELS[branch];
}

function stageByCode(timeline: OrderCoreStageTimeline, code: CoreStageCode | null): CoreStageProjection | null {
  if (code === null) return null;
  const stage = timeline.core_stages.find((item) => item.code === code);
  if (!stage) {
    throw new OrderCoreStageProjectionAdapterError(`案件 ${timeline.case_no} 的核心階段不存在於正式投影。`);
  }
  return stage;
}

function currentStageForTimeline(timeline: OrderCoreStageTimeline, query: OrderCoreStageProjectionQueryParams = {}): CoreStageProjection | null {
  if (query.workbench_scope === 'completed' || query.workbench_scope === 'cancelled') return null;
  return stageByCode(timeline, timeline.current_core_stage_code)
    ?? (query.workbench_scope === 'in_progress' ? historicalCurrentOwnerStageForTimeline(timeline) : null);
}

function historicalCurrentOwnerStageForTimeline(timeline: OrderCoreStageTimeline): CoreStageProjection | null {
  const stage = stageByCode(timeline, timeline.historical_current_owner_stage_code ?? null);
  if (stage?.source.owner === 'Historical Orders') {
    throw new OrderCoreStageProjectionAdapterError(`案件 ${timeline.case_no} 的 immutable baseline 不得冒充正式 owner stage。`);
  }
  return stage;
}

function noticesForStage(
  stage: CoreStageProjection | null,
  kind: 'blockers' | 'warnings',
): readonly CoreStageNoticeViewModel[] {
  if (stage === null) return [];
  return stage[kind].map((notice) => ({
    id: `${stage.code}:${notice.code}`,
    stageLabel: stage.label,
    message: notice.message,
  }));
}

function adaptTimeline(timeline: OrderCoreStageTimeline, query: OrderCoreStageProjectionQueryParams): CoreStageCaseViewModel {
  const currentStage = currentStageForTimeline(timeline, query);
  const historicalCurrentOwnerStage = historicalCurrentOwnerStageForTimeline(timeline);
  return {
    id: timeline.case_no,
    lifecycleStatus: timeline.lifecycle_status,
    branchType: timeline.branch_type,
    branchLabel: coreStageBranchLabel(timeline.branch_type),
    baseRevision: timeline.base_revision,
    currentStage,
    historicalCurrentOwnerStage,
    statusLabel: currentStage
      ? coreStageSubstatusLabel(currentStage.substatus_code)
      : timeline.lifecycle_status,
    clientSettlementLabel: coreStageSubstatusLabel(stageByCode(timeline, 'client_settlement')!.substatus_code),
    staffSettlementLabel: coreStageSubstatusLabel(stageByCode(timeline, 'staff_payout')!.substatus_code),
    blockers: noticesForStage(currentStage, 'blockers'),
    warnings: noticesForStage(currentStage, 'warnings'),
    sourceProjectionDigest: timeline.source_projection_digest,
  };
}

function sameKeys(left: readonly string[], right: readonly string[]): boolean {
  const normalizedLeft = [...left].sort();
  const normalizedRight = [...right].sort();
  return normalizedLeft.length === normalizedRight.length
    && normalizedLeft.every((value, index) => value === normalizedRight[index]);
}

function validateQueryResult(
  page: OrderCoreStageTimelinePage,
  query: OrderCoreStageProjectionQueryParams,
): void {
  if (query.workbench_scope !== undefined) {
    // Validate the server contract; never move or filter mismatched rows locally.
    const allowedStatuses = {
      in_progress: ['待補件', '洽談中', '訂單成立', '服務中', '訂單完成', '成立後未服務', '歷史訂單－未服務', '歷史訂單－服務中'],
      completed: ['訂單完成', '成立後未服務', '歷史訂單－服務完成', '歷史訂單－帳務完成'],
      cancelled: ['訂單取消'],
    }[query.workbench_scope];
    if (page.items.some((item) => !allowedStatuses.includes(item.lifecycle_status))) {
      throw new OrderCoreStageProjectionAdapterError('伺服器回傳的訂單不符合所選分類，請確認服務版本後重新讀取。');
    }
    const normalCompletedMismatch = page.items.some((item) => item.lifecycle_status === '訂單完成' && (
      query.workbench_scope === 'in_progress'
        ? !['client_settlement', 'staff_payout'].includes(item.current_core_stage_code ?? '')
        : query.workbench_scope === 'completed' && item.current_core_stage_code !== null
    ));
    if (normalCompletedMismatch) {
      throw new OrderCoreStageProjectionAdapterError('已完工案件必須依客戶與月嫂結算是否完成分類。');
    }
    if (page.items.some((item) => item.lifecycle_status === '成立後未服務' &&
      (stageByCode(item, 'client_settlement')?.status === 'completed' &&
        stageByCode(item, 'staff_payout')?.status === 'completed') !== (query.workbench_scope === 'completed'))) {
      throw new OrderCoreStageProjectionAdapterError('成立後未服務案件必須依客戶與月嫂結算是否完成分類。');
    }
  }
  if (query.branch_type !== undefined) {
    const mismatch = page.items.find((item) => item.branch_type !== query.branch_type);
    if (mismatch) {
      throw new OrderCoreStageProjectionAdapterError(
        `案件 ${mismatch.case_no} 不符合要求的 ${query.branch_type} 支線。`,
      );
    }
  }
  if (query.historical_lifecycle !== undefined) {
    const expectedStatus = HISTORICAL_LIFECYCLE_STATUS[query.historical_lifecycle];
    const mismatch = page.items.find((item) => item.lifecycle_status !== expectedStatus);
    if (mismatch) {
      throw new OrderCoreStageProjectionAdapterError(
        `案件 ${mismatch.case_no} 不符合要求的 historical lifecycle。`,
      );
    }
  }

  if (query.stage === undefined) {
    if (Object.keys(page.substatus_counts).length !== 0) {
      throw new OrderCoreStageProjectionAdapterError('未指定核心階段時不得回傳子狀態 counts。');
    }
    return;
  }

  const expectedSubstatuses = substatusCodesForStage(query.stage);
  if (!sameKeys(Object.keys(page.substatus_counts), expectedSubstatuses)) {
    throw new OrderCoreStageProjectionAdapterError('子狀態 counts 未完整對應要求的核心階段。');
  }

  for (const item of page.items) {
    const current = currentStageForTimeline(item, query);
    if (current?.code !== query.stage) {
      throw new OrderCoreStageProjectionAdapterError(
        `案件 ${item.case_no} 不符合要求的核心階段。`,
      );
    }
    if (query.substatus_code !== undefined && current.substatus_code !== query.substatus_code) {
      throw new OrderCoreStageProjectionAdapterError(
        `案件 ${item.case_no} 不符合要求的核心階段子狀態。`,
      );
    }
  }
}

export function adaptOrderCoreStageTimelinePage(
  page: OrderCoreStageTimelinePage,
  query: OrderCoreStageProjectionQueryParams,
): OrderCoreStageWorkbenchViewModel {
  validateQueryResult(page, query);
  const substatusOptions = query.stage === undefined
    ? []
    : substatusCodesForStage(query.stage).map((code) => ({
      code,
      label: coreStageSubstatusLabel(code),
      count: page.substatus_counts[code] ?? 0,
    }));

  return {
    items: page.items.map((item) => adaptTimeline(item, query)),
    stageCounts: page.stage_counts,
    substatusOptions,
    historicalLifecycleCounts: page.historical_lifecycle_counts,
    nextCursor: page.next_cursor,
    etag: page.etag,
  };
}
