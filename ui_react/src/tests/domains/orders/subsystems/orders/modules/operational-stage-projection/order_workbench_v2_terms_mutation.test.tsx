import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { UnsavedChangesProvider, useUnsavedNavigation } from '../../../../../../../components/UnsavedChanges';
import {
  CORE_STAGE_CODES,
  SUBSTATUS_BY_STAGE_STATUS,
  type CoreStageCode,
} from '../../../../../../../api/orders/order_core_stage_projection_schemas';

import {
  OrderTermsMutationPanel,
  calculateDailyServiceHours,
  validateServiceTimeWindow,
} from '../../../../../../../components/OrderTermsMutationPanel';

import { OrderMutationValidationError, OrderMutationConflictError } from '../../../../../../../api/orders/order_mutation_errors';
import { schedulePrecisionClient } from '../../../../../../../api/scheduling/schedule_precision_client';

const mocks = vi.hoisted(() => ({
  getCoreStageTimelines: vi.fn(),
  loadSummaries: vi.fn(),
  getOrderDetail: vi.fn(),
  getOrderTerms: vi.fn(),
  getAssignmentPlan: vi.fn(),
  queryTerms: vi.fn(),
  previewTerms: vi.fn(),
  applyTerms: vi.fn(),
}));

vi.mock('../../../../../../../api/orders/order_core_stage_projection_client', () => ({
  orderCoreStageProjectionClient: {
    getCoreStageTimelines: mocks.getCoreStageTimelines,
  },
}));

vi.mock('../../../../../../../api/orders/order_query_client', () => ({
  loadAllOrderSummaries: mocks.loadSummaries,
  ordersQueryClient: {
    getOrderSummaries: vi.fn(),
    getOrderDetail: mocks.getOrderDetail,
    getOrderTerms: mocks.getOrderTerms,
    getAssignmentPlan: mocks.getAssignmentPlan,
  },
}));

vi.mock('../../../../../../../api/orders/order_terms_mutation_client', () => ({
  orderTermsMutationClient: {
    query: mocks.queryTerms,
    preview: mocks.previewTerms,
    apply: mocks.applyTerms,
  },
}));

const STAGE_LABELS: Readonly<Record<CoreStageCode, string>> = {
  intake_validation: '進件與資料完整性驗證',
  matching_pool: '建立候選月嫂池',
  caregiver_line_delivery: '詢問月嫂接案意願',
  caregiver_willingness_reply: '等待月嫂意願回覆',
  formal_recommendation: '推薦月嫂給客戶確認',
  external_signing_dispatch: '建立契約並送交外部簽署平台',
  deposit_settlement: '客戶定金核銷',
  external_signing_completion: '雙方外部簽署完成',
  confirmed_service_dates: '服務日期確認',
  formal_service: '排班與服務履約',
  service_completion: '完工／服務完成確認',
  client_settlement: '客戶端結算',
  staff_payout: '月嫂端結算',
};

function stage(code: CoreStageCode) {
  const status = code === 'intake_validation' ? 'in_progress' as const : 'completed' as const;
  return {
    ordinal: CORE_STAGE_CODES.indexOf(code) + 1,
    code,
    label: STAGE_LABELS[code],
    owner: `owner-${code}`,
    status,
    substatus_code: SUBSTATUS_BY_STAGE_STATUS[code][status],
    source: { owner: `source-${code}`, identity: `${code}:CASE-TERMS`, version: 7 },
    occurred_at: null,
    blockers: [],
    warnings: [],
    available_read_actions: [],
    availability_reason: null,
  };
}

function corePage() {
  const stageCounts = Object.fromEntries(CORE_STAGE_CODES.map((code) => [code, 0]));
  stageCounts.intake_validation = 1;
  return {
    items: [{
      case_no: 'CASE-TERMS',
      base_revision: 3,
      lifecycle_status: '訂單成立',
      branch_type: 'normal',
      current_core_stage_code: 'intake_validation',
      current_core_stage_ordinal: 1,
      historical_current_owner_stage_code: null,
      historical_current_owner_stage_ordinal: null,
      core_stages: CORE_STAGE_CODES.map(stage),
      source_projection_digest: 'd'.repeat(64),
    }],
    stage_counts: stageCounts,
    substatus_counts: {},
    historical_lifecycle_counts: {
      unserved: 0,
      in_service: 0,
      service_completed: 0,
      accounting_completed: 0,
    },
    next_cursor: null,
    etag: 'e'.repeat(64),
  };
}

function orderTerms() {
  return {
    case_no: 'CASE-TERMS',
    order_version: 12,
    scheduling_version: 13,
    scheduling_generation: 2,
    client_finance_version: 5,
    payroll_version: 6,
    service_data_locked: false,
    terms: {
      planned_start_date: '2026-10-01',
      service_days: 20,
      service_hours_per_day: 9,
      requires_cooking: true,
      floor_fee_ntd: 0,
      service_time: { start_time: '08:00:00', end_time: '17:00:00', end_day_offset: 0 },
    },
  };
}

function refreshedOrderTerms() {
  return {
    ...orderTerms(),
    order_version: 13,
    scheduling_version: 14,
    scheduling_generation: 3,
    client_finance_version: 6,
    payroll_version: 7,
    terms: {
      ...orderTerms().terms,
      service_days: 21,
    },
  };
}

async function openTermsPanel(): Promise<HTMLElement> {
  const query = await mocks.getOrderTerms('CASE-TERMS');
  render(<OrderTermsMutationPanel caseNo="CASE-TERMS" query={query} />);
  const panel = screen.getByRole('heading', { name: '預覽與儲存服務條件' }).closest('section');
  if (!(panel instanceof HTMLElement)) throw new Error('找不到名冊沿用的訂單條款操作區');
  return panel;
}

async function previewAndApply(panel: HTMLElement) {
  fireEvent.change(within(panel).getByLabelText('服務天數'), { target: { value: '21' } });
  fireEvent.change(within(panel).getByLabelText('條款變更原因'), { target: { value: '客戶確認延長一天' } });
  fireEvent.click(within(panel).getByRole('button', { name: '儲存服務條件' }));
  await waitFor(() => expect(mocks.previewTerms).toHaveBeenCalled());
  expect(within(panel).queryByRole('button', { name: '確認儲存服務條件' })).not.toBeInTheDocument();
}

describe('名冊沿用訂單條款操作', () => {
  beforeEach(() => {
    Object.values(mocks).forEach((mock) => mock.mockReset());
    mocks.getCoreStageTimelines.mockResolvedValue(corePage());
    mocks.loadSummaries.mockResolvedValue({ items: [], next_cursor: null, etag: 'f'.repeat(64) });
    mocks.getOrderDetail.mockResolvedValue({
      case_no: 'CASE-TERMS',
      client_id: 88,
      staff_id: null,
      client_name: '條款測試客戶',
      staff_name: null,
      order_status: '訂單成立',
      identity_status: '一般市民',
      cancel_reason: null,
      line_group_id: null,
      contract_identity: null,
      actual_start_date: null,
      actual_end_date: null,
      deposit_date: null,
      start_date: '2026-10-01',
      end_date: '2026-10-20',
      service_days: 20,
      service_hours_per_day: 9,
      deposit_service_days: null,
      floor_fee: 0,
      custom_rest_dates: null,
    });
    mocks.getOrderTerms.mockResolvedValue(orderTerms());
    mocks.getAssignmentPlan.mockResolvedValue({
      case_no: 'CASE-TERMS',
      order_version: 12,
      scheduling_version: 13,
      scheduling_generation: 2,
      client_finance_version: 5,
      payroll_version: 6,
      contracted_service_days: 20,
      service_hours_per_day: 9,
      service_started: false,
      assignments: [],
    });
    mocks.queryTerms.mockResolvedValue(refreshedOrderTerms());
    mocks.previewTerms.mockResolvedValue({
      before: orderTerms().terms,
      after: { ...orderTerms().terms, service_days: 21 },
      order_version: 12,
      scheduling_version: 13,
      scheduling_generation: 2,
      client_finance_version: 5,
      payroll_version: 6,
      scheduling: {},
      client_finance_impact: {},
      payroll_impact: {},
      lifecycle_impact: {},
      requires_formal_apply: true,
      preview_fingerprint: 'a'.repeat(64),
    });
    mocks.applyTerms.mockResolvedValue({
      case_no: 'CASE-TERMS',
      order_version: 13,
      scheduling_version: 14,
      scheduling_generation: 3,
      client_finance_version: 6,
      payroll_version: 7,
      lifecycle_status: '訂單成立',
      service_data_lock_formed: false,
      cancelled_assignment_ids: [],
      created_assignment_keys: [],
      official_service_day_count: 21,
      official_service_hours: 189,
      preview_fingerprint: 'a'.repeat(64),
    });
  });

  it('一次儲存依序執行既有 Preview、Apply 與正式回讀，保留選填原因及所有版本', async () => {
    const panel = await openTermsPanel();
    const advanced = corePage();
    advanced.items[0]!.current_core_stage_code = 'formal_recommendation';
    advanced.items[0]!.current_core_stage_ordinal = 5;
    mocks.getCoreStageTimelines.mockResolvedValue(advanced);

    fireEvent.change(within(panel).getByLabelText('服務天數'), { target: { value: '21' } });
    window.alert = vi.fn();
    expect(mocks.applyTerms).not.toHaveBeenCalled();
    fireEvent.change(within(panel).getByLabelText('條款變更原因'), { target: { value: '客戶確認延長一天' } });
    fireEvent.click(within(panel).getByRole('button', { name: '儲存服務條件' }));

    await waitFor(() => expect(mocks.previewTerms).toHaveBeenCalledWith('CASE-TERMS', {
      proposed_terms: {
        planned_start_date: '2026-10-01',
        service_days: 21,
        service_hours_per_day: 9,
        requires_cooking: true,
        floor_fee_ntd: 0,
        service_time: { start_time: '08:00:00', end_time: '17:00:00', end_day_offset: 0 },
      },
    }, expect.objectContaining({ signal: expect.anything() })));
    await expect(mocks.previewTerms.mock.results[0].value).resolves.toMatchObject({
      order_version: 12, scheduling_version: 13, client_finance_version: 5, payroll_version: 6,
    });
    expect(within(panel).queryByRole('button', { name: '確認儲存服務條件' })).not.toBeInTheDocument();
    expect(window.alert).not.toHaveBeenCalled();

    await waitFor(() => expect(mocks.applyTerms).toHaveBeenCalledWith(
      'CASE-TERMS',
      expect.objectContaining({
        expected_order_version: 12,
        expected_scheduling_version: 13,
        expected_client_finance_version: 5,
        expected_payroll_version: 6,
        preview_fingerprint: 'a'.repeat(64),
        requires_formal_apply: true,
        reason: '客戶確認延長一天',
        proposed_terms: expect.objectContaining({ service_days: 21 }),
      }),
      expect.objectContaining({ idempotencyKey: expect.stringMatching(/^orders-terms-ui-CASE-TERMS-/) }),
    ));
    await waitFor(() => expect(mocks.queryTerms).toHaveBeenCalledWith('CASE-TERMS'));
    expect(await within(panel).findByText(/服務條件已儲存並重新讀取確認；合約服務 21 日。/)).toBeInTheDocument();
    expect(within(panel).getByLabelText('服務天數')).toHaveValue(21);
    expect(panel).toBeVisible();
  });

  it('普通保存結果不明時只讀回確認，不重播提交', async () => {
    const query = {
      ...orderTerms(),
      client_finance_version: null,
      payroll_version: null,
    };
    mocks.getOrderTerms.mockResolvedValue(query);
    mocks.previewTerms.mockResolvedValue({
      before: query.terms,
      after: { ...query.terms, planned_start_date: '2026-10-02' },
      order_version: 12,
      scheduling_version: 13,
      scheduling_generation: 2,
      client_finance_version: null,
      payroll_version: null,
      scheduling: {},
      client_finance_impact: null,
      payroll_impact: null,
      lifecycle_impact: {},
      requires_formal_apply: false,
      preview_fingerprint: 'b'.repeat(64),
    });
    mocks.applyTerms.mockRejectedValueOnce(new Error('connection interrupted'));
    mocks.queryTerms.mockResolvedValue({
      ...query,
      order_version: 13,
      scheduling_version: 13,
      scheduling_generation: 2,
      terms: { ...query.terms, planned_start_date: '2026-10-02' },
    });
    const panel = await openTermsPanel();

    fireEvent.change(within(panel).getByLabelText('約定服務開始日'), { target: { value: '2026-10-02' } });
    fireEvent.click(within(panel).getByRole('button', { name: '儲存服務條件' }));
    await waitFor(() => expect(mocks.previewTerms).toHaveBeenCalledOnce());
    await expect(mocks.previewTerms.mock.results[0].value).resolves.toMatchObject({
      client_finance_version: null, payroll_version: null,
    });
    expect(within(panel).queryByRole('button', { name: '確認儲存服務條件' })).not.toBeInTheDocument();

    await waitFor(() => expect(mocks.applyTerms).toHaveBeenCalledWith(
      'CASE-TERMS',
      expect.objectContaining({
        expected_client_finance_version: null,
        expected_payroll_version: null,
        requires_formal_apply: false,
      }),
      {},
    ));
    expect(await within(panel).findByText(/服務條件已儲存並重新讀取確認/)).toBeInTheDocument();
    expect(mocks.applyTerms).toHaveBeenCalledTimes(1);
    expect(within(panel).queryByRole('button', { name: '重播同一筆條款提交' })).not.toBeInTheDocument();
    expect(within(panel).getByLabelText('約定服務開始日')).toHaveValue('2026-10-02');
  });

  it('已有正式日期的天數變更受阻時導向服務安排且不套用', async () => {
    mocks.previewTerms.mockRejectedValue(new OrderMutationValidationError({
      code: 'confirmed_service_dates_reconfirmation_required',
      message: '須先核對正式服務日期。',
    }));
    const panel = await openTermsPanel();
    fireEvent.change(within(panel).getByLabelText('服務天數'), { target: { value: '21' } });
    fireEvent.click(within(panel).getByRole('button', { name: '儲存服務條件' }));
    expect(await within(panel).findByRole('alert')).toHaveTextContent('本案已有服務日期');
    expect(within(panel).getByRole('alert')).toHaveTextContent('本面板精算完整替代日期');
    expect(within(panel).getByRole('alert')).toHaveTextContent('本次未儲存任何變更');
    expect(mocks.applyTerms).not.toHaveBeenCalled();
  });

  it.each(['preview', 'apply'] as const)('服務條款 %s 被拒時保留原因代碼，不顯示結果未明', async stage => {
    const reject = stage === 'preview' ? mocks.previewTerms : mocks.applyTerms;
    reject.mockRejectedValueOnce(new OrderMutationValidationError({
      code: 'order_terms_unclassified_validation',
      message: '請核對本案服務時段。',
      fieldErrors: [{ field: 'service_time', code: 'incomplete', message: '未填結束時間' }],
      domainBlockers: ['service_time_recheck'],
    }));
    const panel = await openTermsPanel();
    fireEvent.change(within(panel).getByLabelText('服務天數'), { target: { value: '21' } });
    fireEvent.click(within(panel).getByRole('button', { name: '儲存服務條件' }));
    const alert = await within(panel).findByRole('alert');
    expect(alert).toHaveTextContent('原因代碼：order_terms_unclassified_validation');
    expect(alert).toHaveTextContent('請核對本案服務時段。');
    expect(alert).toHaveTextContent('service_time：未填結束時間');
    expect(alert).toHaveTextContent('service_time_recheck');
    expect(mocks.applyTerms).toHaveBeenCalledTimes(stage === 'preview' ? 0 : 1);
    expect(within(panel).queryByRole('button', { name: '重播同一筆條款提交' })).not.toBeInTheDocument();
  });

  it('服務時段不完整時說明應補哪些欄位', async () => {
    mocks.previewTerms.mockRejectedValueOnce(new OrderMutationValidationError({
      code: 'service_time_terms_required',
      message: 'Orders Terms request was rejected.',
    }));
    const panel = await openTermsPanel();
    fireEvent.change(within(panel).getByLabelText('服務天數'), { target: { value: '21' } });
    fireEvent.click(within(panel).getByRole('button', { name: '儲存服務條件' }));
    expect(await within(panel).findByRole('alert')).toHaveTextContent('請補齊開始與結束時間');
    expect(mocks.applyTerms).not.toHaveBeenCalled();
  });

  it('預覽 fingerprint 不匹配時顯示可辨識錯誤並要求重新預覽', async () => {
    mocks.applyTerms.mockRejectedValueOnce(new OrderMutationConflictError({
      code: 'stale_preview', message: 'The business facts changed after Preview.',
    }));
    const panel = await openTermsPanel();

    await previewAndApply(panel);

    expect(await within(panel).findByRole('alert')).toHaveTextContent(
      '預覽已過期：正式資料已變更，請重新檢查條款變更後再套用。',
    );
    expect(within(panel).queryByRole('button', { name: '確認儲存服務條件' })).not.toBeInTheDocument();
    expect(mocks.queryTerms).not.toHaveBeenCalled();
  });

  it('版本不匹配時顯示可辨識錯誤並要求重新預覽', async () => {
    mocks.applyTerms.mockRejectedValueOnce(new OrderMutationConflictError({
      code: 'order_version_conflict', message: 'The order version changed before Apply.',
    }));
    const panel = await openTermsPanel();

    await previewAndApply(panel);

    expect(await within(panel).findByRole('alert')).toHaveTextContent(
      '版本已變更：正式資料已更新，請重新檢查條款變更後再套用。',
    );
    expect(within(panel).queryByRole('button', { name: '確認儲存服務條件' })).not.toBeInTheDocument();
    expect(mocks.queryTerms).not.toHaveBeenCalled();
  });

  it('直接輸入的時數保留，並可明確採用目前時段的建議時數', async () => {
    const panel = await openTermsPanel();
    const hoursInput = within(panel).getByLabelText('每日服務時數');
    fireEvent.change(hoursInput, { target: { value: '7.5' } });
    expect(hoursInput).toHaveValue(7.5);

    fireEvent.click(within(panel).getByRole('button', { name: '展開調整' }));
    // Change start time to 09:00 (09:00~17:00 = 8 hours)
    fireEvent.change(within(panel).getByLabelText('每日開始時間'), { target: { value: '09:00' } });
    expect(hoursInput).toHaveValue(7.5);
    expect(within(panel).getByText(/目前時段建議 8 小時/)).toBeInTheDocument();

    // Change end time to 18:00 (09:00~18:00 = 9 hours)
    fireEvent.change(within(panel).getByLabelText('每日結束時間'), { target: { value: '18:00' } });
    expect(hoursInput).toHaveValue(7.5);

    // Change end time earlier than start time on same day -> invalid
    fireEvent.change(within(panel).getByLabelText('每日結束時間'), { target: { value: '08:00' } });
    expect(within(panel).getByText('每日結束時間須晚於開始時間；若為跨日服務，請將「結束時間是否跨日」設為隔日。')).toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: '儲存服務條件' })).toBeDisabled();

    // Switch offset to 隔日 -> 09:00 to 08:00 (+1 day) = 23 hours
    fireEvent.change(within(panel).getByLabelText('結束時間是否跨日'), { target: { value: '1' } });
    fireEvent.click(within(panel).getByRole('button', { name: '採用建議時數' }));
    expect(hoursInput).toHaveValue(23);
    expect(within(panel).queryByText('每日結束時間須晚於開始時間；若為跨日服務，請將「結束時間是否跨日」設為隔日。')).not.toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: '儲存服務條件' })).not.toBeDisabled();
  });

  it('下廚需求尚未確認時仍可單獨修改服務時段並保留 unknown', async () => {
    mocks.getOrderTerms.mockResolvedValueOnce({
      ...orderTerms(),
      terms: { ...orderTerms().terms, requires_cooking: null },
    });
    const panel = await openTermsPanel();

    expect(within(panel).queryByLabelText('下廚料理需求')).not.toBeInTheDocument();
    fireEvent.change(within(panel).getByLabelText('每日開始時間'), {
      target: { value: '09:00' },
    });
    const previewButton = within(panel).getByRole('button', {
      name: '儲存服務條件',
    });
    expect(previewButton).not.toBeDisabled();
    fireEvent.click(previewButton);

    await waitFor(() => expect(mocks.previewTerms).toHaveBeenCalledWith(
      'CASE-TERMS',
      expect.objectContaining({
        proposed_terms: expect.objectContaining({
          requires_cooking: null,
          service_hours_per_day: 9,
          service_time: {
            start_time: '09:00:00',
            end_time: '17:00:00',
            end_day_offset: 0,
          },
        }),
      }),
      expect.objectContaining({ signal: expect.anything() }),
    ));
  });

  it('載入時保留已保存的 service_hours_per_day，不因未修改的時段自動覆寫', async () => {
    mocks.getOrderTerms.mockResolvedValueOnce({
      ...orderTerms(),
      terms: {
        ...orderTerms().terms,
        service_hours_per_day: 8,
        service_time: { start_time: '09:00:00', end_time: '18:00:00', end_day_offset: 0 },
      },
    });
    const panel = await openTermsPanel();
    const hoursInput = within(panel).getByLabelText('每日服務時數');
    expect(hoursInput).toHaveValue(8);
  });

  it('點擊常用班次快捷按鈕時可一鍵帶入起訖時段、偏移與計算時數', async () => {
    const panel = await openTermsPanel();
    const hoursInput = within(panel).getByLabelText('每日服務時數');
    const startSelect = within(panel).getByLabelText('每日開始時間');
    const endSelect = within(panel).getByLabelText('每日結束時間');
    const offsetSelect = within(panel).getByLabelText('結束時間是否跨日');

    fireEvent.click(within(panel).getByRole('button', { name: '4h 上午 (09:00~13:00)' }));
    expect(startSelect).toHaveValue('09:00');
    expect(endSelect).toHaveValue('13:00');
    expect(offsetSelect).toHaveValue('0');
    expect(hoursInput).toHaveValue(4);

    fireEvent.click(within(panel).getByRole('button', { name: '8h (08:30~17:00)' }));
    expect(startSelect).toHaveValue('08:30');
    expect(endSelect).toHaveValue('17:00');
    expect(offsetSelect).toHaveValue('0');
    expect(hoursInput).toHaveValue(8);
  });
});

describe('calculateDailyServiceHours 純函式計算', () => {
  it('同日標準時段計算正確整數時數', () => {
    expect(calculateDailyServiceHours('09:00', '18:00', '0')).toBe(9);
    expect(calculateDailyServiceHours('09:00', '17:00', '0')).toBe(8);
    expect(calculateDailyServiceHours('08:30', '17:30', '0')).toBe(9);
    expect(calculateDailyServiceHours('08:00', '20:00', '0')).toBe(12);
  });

  it('跨日（隔日）時段計算正確整數時數與 24 小時全日服務', () => {
    expect(calculateDailyServiceHours('20:00', '08:00', '1')).toBe(12);
    expect(calculateDailyServiceHours('09:00', '09:00', '1')).toBe(24);
    expect(calculateDailyServiceHours('18:00', '06:00', '1')).toBe(12);
  });

  it('同日結束時間早於或等於開始時間時回傳 null', () => {
    expect(calculateDailyServiceHours('18:00', '09:00', '0')).toBeNull();
    expect(calculateDailyServiceHours('09:00', '09:00', '0')).toBeNull();
  });

  it('允許半小時刻度，其他分鐘數回傳 null', () => {
    expect(calculateDailyServiceHours('08:30', '17:00', '0')).toBe(8);
    expect(calculateDailyServiceHours('09:00', '17:30', '0')).toBe(8);
    expect(calculateDailyServiceHours('08:00', '12:15', '0')).toBeNull();
  });

  it('單日時數超過 24 小時回傳 null', () => {
    expect(calculateDailyServiceHours('08:00', '17:00', '1')).toBeNull();
  });

  it('格式錯誤或無效時間回傳 null', () => {
    expect(calculateDailyServiceHours('', '18:00', '0')).toBeNull();
    expect(calculateDailyServiceHours('invalid', '18:00', '0')).toBeNull();
    expect(calculateDailyServiceHours('25:00', '18:00', '0')).toBeNull();
  });
});

describe('validateServiceTimeWindow 驗證與提示', () => {
  it('合法時段回傳 null', () => {
    expect(validateServiceTimeWindow('09:00', '18:00', '0')).toBeNull();
    expect(validateServiceTimeWindow('20:00', '08:00', '1')).toBeNull();
  });

  it('同日結束時間早於開始時間時提示隔日', () => {
    expect(validateServiceTimeWindow('18:00', '09:00', '0')).toBe(
      '每日結束時間須晚於開始時間；若為跨日服務，請將「結束時間是否跨日」設為隔日。',
    );
  });

  it('超過 24 小時提示上限', () => {
    expect(validateServiceTimeWindow('08:00', '17:00', '1')).toBe('單日服務時數不可超過 24 小時。');
  });

  it('半小時合法，其他分鐘數提示 0.5 小時刻度', () => {
    expect(validateServiceTimeWindow('09:00', '17:30', '0')).toBeNull();
    expect(validateServiceTimeWindow('09:00', '17:15', '0')).toBe(
      '每日服務時數須以 0.5 小時為單位（目前計算為 8.25 小時）。',
    );
  });
});


describe('Issue326 replacement dates and allocation from the Terms UI', () => {
  beforeEach(() => { vi.restoreAllMocks(); Object.values(mocks).forEach((mock) => mock.mockReset()); });
  it.each([[false, 'none'], [true, 'none'], [true, 'readback'], [true, 'unknown'], [true, 'leave']] as const)('40→30 handles save and navigation (assigned=%s, failure=%s)', async (assigned, failure) => {
    const dates = Array.from({ length: 30 }, (_, i) => `2026-10-${String(i + 1).padStart(2, '0')}`);
    const query = { ...orderTerms(), service_mode: null, terms: { ...orderTerms().terms, service_days: 40 }, confirmed_service_dates: [...dates, ...Array.from({ length: 10 }, (_, i) => `2026-11-${String(i+1).padStart(2,'0')}`)], confirmed_service_date_version: 1,
      assignments: assigned ? [{ assignment_id: 9, staff_id: 3, service_days: 20 }, { assignment_id: 10, staff_id: 4, service_days: 20 }] : [] };
    const calculate = vi.spyOn(schedulePrecisionClient, 'calculate').mockResolvedValue({
      actual_start_date: '2026-10-01', actual_end_date: '2026-10-30', target_service_days: 30, total_calendar_days: 30, actual_work_days_count: 30, rest_days_count: 0, national_holidays_found: [], total_estimated_salary: null, weekly_stats: [],
      day_by_day: dates.map((date, i) => ({ date, day_num: i+1, is_work_day: true, is_rest_day: false, holiday_name: null })),
    });
    mocks.previewTerms.mockImplementation(async (_case, payload) => ({ before: query.terms, after: payload.proposed_terms, order_version: 12, scheduling_version: 13, scheduling_generation: 2, client_finance_version: 5, payroll_version: 6, scheduling: {}, client_finance_impact: {}, payroll_impact: {}, lifecycle_impact: {}, requires_formal_apply: true, preview_fingerprint: 'a'.repeat(64) }));
    mocks.applyTerms.mockResolvedValue({ case_no: 'CASE-TERMS', order_version: 13, scheduling_version: 14, scheduling_generation: 3, client_finance_version: 5, payroll_version: 6, lifecycle_status: '洽談中', service_data_lock_formed: false, cancelled_assignment_ids: assigned ? [9, 10] : [], created_assignment_keys: [], official_service_day_count: assigned ? 30 : 0, official_service_hours: assigned ? 270 : 0, preview_fingerprint: 'a'.repeat(64) });
    mocks.queryTerms.mockImplementation(async () => ({ ...query, order_version: 13, scheduling_version: 14, terms: mocks.applyTerms.mock.calls[0][1].proposed_terms, confirmed_service_dates: dates }));
    if (failure === 'readback') mocks.queryTerms.mockRejectedValueOnce(new Error('readback unavailable'));
    if (failure === 'unknown' || failure === 'leave') mocks.applyTerms.mockRejectedValueOnce(new Error('connection interrupted'));
    function TermsDrawer() {
      const [open, setOpen] = useState(true);
      const [busy, setBusy] = useState(false);
      const { requestLeave } = useUnsavedNavigation();
      if (!open) return <p>已離開案件</p>;
      return <>
        <button disabled={busy} onClick={() => requestLeave(() => setOpen(false))}>關閉案件</button>
        <OrderTermsMutationPanel caseNo="CASE-TERMS" query={query} onEditStateChange={({ busy }) => setBusy(busy)} />
      </>;
    }
    render(<UnsavedChangesProvider><TermsDrawer /></UnsavedChangesProvider>);
    fireEvent.change(screen.getByLabelText('服務天數'), { target: { value: '30' } });
    expect(screen.getByRole('button', { name: '儲存服務條件' })).toBeDisabled();
    expect(screen.getByText('本案尚未設定排休方式，請先選擇。')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '連續服務' }));
    await screen.findByText('依「連續服務」：2026-10-01 ～ 2026-10-30，共 30 天');
    expect(calculate).toHaveBeenCalledWith({ case_no: 'CASE-TERMS', actual_start_date: '2026-10-01', target_service_days: 30, service_mode: '連續服務' }, { signal: expect.any(AbortSignal) });
    if (assigned) {
      expect(screen.getByRole('button', { name: '儲存服務條件' })).toBeDisabled();
      expect(screen.getByText('已分配 40 / 30 天')).toBeInTheDocument();
      fireEvent.change(screen.getByLabelText('指派 9 新服務天數'), { target: { value: '12' } });
      expect(screen.getByText('已分配 32 / 30 天')).toBeInTheDocument();
      fireEvent.change(screen.getByLabelText('指派 10 新服務天數'), { target: { value: '18' } });
      expect(screen.getByText('已分配 30 / 30 天')).toBeInTheDocument();
    }
    fireEvent.change(screen.getByLabelText('條款變更原因'), { target: { value: '合成縮減服務驗收' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存服務條件' }));
    expect(screen.queryByRole('button', { name: '確認儲存服務條件' })).not.toBeInTheDocument();
    if (failure === 'readback') {
      await screen.findByText(/條款已套用，但正式回讀失敗/);
      expect(screen.queryByText(/服務條件已儲存並重新讀取確認/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: '重新讀取已提交條款' }));
    }
    if (failure === 'unknown' || failure === 'leave') {
      await screen.findByText(/送出結果尚未確認/);
      expect(screen.getByLabelText('服務天數')).toBeDisabled();
      expect(screen.getByRole('button', { name: '關閉案件' })).toBeEnabled();
      if (failure === 'leave') {
        fireEvent.click(screen.getByRole('button', { name: '關閉案件' }));
        fireEvent.click(await screen.findByRole('button', { name: '捨棄變更並離開' }));
        expect(screen.getByText('已離開案件')).toBeInTheDocument();
        expect(mocks.applyTerms).toHaveBeenCalledTimes(1);
        return;
      }
      fireEvent.click(screen.getByRole('button', { name: '重播同一筆條款提交' }));
    }
    await screen.findByText(/服務條件已儲存並重新讀取確認/);
    expect(mocks.applyTerms).toHaveBeenCalledTimes(failure === 'unknown' ? 2 : 1);
    if (failure === 'unknown') expect(mocks.applyTerms.mock.calls[1]).toEqual(mocks.applyTerms.mock.calls[0]);
    const payload = mocks.applyTerms.mock.calls[0][1];
    expect(payload.proposed_terms.service_days).toBe(30);
    expect(payload.proposed_terms).not.toHaveProperty('actual_start_date');
    expect(payload.replacement_service_dates).toEqual(dates);
    expect(payload.replacement_allocations).toEqual(assigned ? [{ assignment_id: 9, service_days: 12 }, { assignment_id: 10, service_days: 18 }] : []);
    expect(screen.getByLabelText('服務天數')).toHaveValue(30);
    expect(mocks.queryTerms).toHaveBeenCalledWith('CASE-TERMS');
  });
});
