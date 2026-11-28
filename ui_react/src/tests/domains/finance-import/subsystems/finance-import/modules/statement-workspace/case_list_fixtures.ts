import type { CaseAccounting } from '../../../../../../../api/finance_import/finance_accounting_client';
import type { ordersQueryClient } from '../../../../../../../api/orders/order_query_client';
import {
  CORE_STAGE_CODES,
  SUBSTATUS_BY_STAGE_STATUS,
  OrderCoreStageTimelinePageSchema,
  type OrderCoreStageTimelinePage,
} from '../../../../../../../api/orders/order_core_stage_projection_schemas';

export type SummaryPage = Awaited<ReturnType<typeof ordersQueryClient.getOrderSummaries>>;
export type Version = 'v' | 'old' | 'new';
export const cases = Array.from({ length: 201 }, (_, index) => `CASE-${String(index + 1).padStart(3, '0')}`);
export const lastCase = 'CASE-201';
export const firstCase = 'CASE-001';

export function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

export function summaryPage(items: string[], version: Version, next_cursor: string | null = null): SummaryPage {
  return {
    items: items.map(case_no => ({
      case_no, client_name: version === 'new' ? '合成新版客戶' : '合成舊版客戶', order_status: '訂單成立',
      staff_name: null, identity_status: null, start_date: null, end_date: null,
      actual_start_date: null, actual_end_date: null, service_days: null, total_employer_self_pay_payable: null,
    })),
    next_cursor, etag: 'a'.repeat(64),
  };
}

export function stagePage(items: string[], version: Version, next_cursor: string | null = null): OrderCoreStageTimelinePage {
  const newCount = version === 'new' ? 201 : 200;
  return OrderCoreStageTimelinePageSchema.parse({
    items: items.map(case_no => {
      const current = case_no === lastCase && version !== 'new' ? 7 : 8;
      return {
        case_no, base_revision: version === 'new' ? 1 : 0, lifecycle_status: '訂單成立', branch_type: 'normal',
        current_core_stage_code: current === 7 ? 'external_signing_completion' : 'deposit_settlement',
        current_core_stage_ordinal: current, historical_current_owner_stage_code: null, historical_current_owner_stage_ordinal: null,
        source_projection_digest: 'b'.repeat(64),
        core_stages: CORE_STAGE_CODES.map((code, index) => {
          const status = index + 1 < current ? 'completed' : index + 1 === current ? 'in_progress' : 'not_started';
          return {
            ordinal: index + 1, code, label: code, owner: 'Synthetic owner', status,
            substatus_code: SUBSTATUS_BY_STAGE_STATUS[code][status],
            source: { owner: 'Synthetic owner', identity: case_no, version: version === 'new' ? 1 : 0 },
            occurred_at: null, blockers: [], warnings: [], available_read_actions: [], availability_reason: null,
          };
        }),
      };
    }),
    stage_counts: Object.fromEntries(CORE_STAGE_CODES.map(code => [code, code === 'deposit_settlement' ? newCount : code === 'external_signing_completion' ? 201 - newCount : 0])),
    substatus_counts: {}, historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 },
    next_cursor, etag: 'b'.repeat(64),
  });
}

export function accounting(case_no: string): CaseAccounting {
  return {
    case_no, client_name: '合成客戶', receivable_ntd: 6000, received_ntd: 0, payable_ntd: null, paid_ntd: null,
    staff_receivable_ntd: 12000, pending_warning_count: 0, client_items: [], staff_items: [], transactions: [], warnings: [],
    ongoing_completed: false,
    collection_progress: { stage: 'deposit', sources_complete: true, expected_ntd: 6000, received_ntd: 0, remaining_ntd: 6000, due_date: '2099-11-05' },
  };
}
