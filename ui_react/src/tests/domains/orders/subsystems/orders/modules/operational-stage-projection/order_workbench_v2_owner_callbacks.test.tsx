import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrderTermsMutationPanel } from '../../../../../../../components/OrderTermsMutationPanel';
import { OrderCandidateContactStatusPanel } from '../../../../../../../components/OrderCandidateContactStatusPanel';
import { OrderAssignmentPlanPanel } from '../../../../../../../components/OrderAssignmentPlanPanel';
import { OrderFormalRecommendationPanel } from '../../../../../../../components/OrderFormalRecommendationPanel';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import type { OrderTerms } from '../../../../../../../api/orders/order_query_schemas';
import type { CustomerConfirmationPreview } from '../../../../../../../api/scheduling/matching_plan_communication_client';

const mocks = vi.hoisted(() => ({ termsQuery: vi.fn(), termsPreview: vi.fn(), termsApply: vi.fn(), pool: vi.fn(), willingness: vi.fn(),
  createWillingnessCommand: vi.fn(), assignment: vi.fn(), active: vi.fn(), contact: vi.fn(), previewConfirmation: vi.fn(), sendConfirmation: vi.fn() }));
vi.mock('../../../../../../../api/orders/order_terms_mutation_client', () => ({ orderTermsMutationClient: { query: mocks.termsQuery, preview: mocks.termsPreview, apply: mocks.termsApply } }));
vi.mock('../../../../../../../api/scheduling/candidate_contact_pool_client', () => ({
  createCandidateWillingnessCommand: mocks.createWillingnessCommand,
  candidateContactPoolClient: { query: mocks.pool, recordWillingness: mocks.willingness },
}));
vi.mock('../../../../../../../api/orders/order_query_client', () => ({ ordersQueryClient: { getAssignmentPlan: mocks.assignment } }));
vi.mock('../../../../../../../api/staff_directory/staff_directory_client', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../../../../api/staff_directory/staff_directory_client')>(),
  loadActiveStaffIds: vi.fn(async () => new Set([8])),
}));
vi.mock('../../../../../../../api/scheduling/waiting_deposit_lock_client', () => ({ waitingDepositLockClient: { queryPlan: mocks.active } }));
vi.mock('../../../../../../../api/scheduling/matching_plan_communication_client', () => ({ matchingPlanCommunicationClient: {
  queryContactState: mocks.contact,
  previewCustomerConfirmation: mocks.previewConfirmation,
  sendCustomerConfirmation: mocks.sendConfirmation,
} }));
vi.mock('../../../../../../../components/ServiceBeforeReplacementActions', () => ({ ServiceBeforeReplacementActions: ({ onCommitted }: { onCommitted: () => Promise<void> }) => (
  <button type="button" onClick={() => void onCommitted()}>模擬正式更換完成</button>
) }));
vi.mock('../../../../../../../components/MatchingScheduleAndAssignmentActions', () => ({ MatchingScheduleAndAssignmentActions: () => null }));
const CASE = 'CASE-OWNER-CALLBACK';
function terms(updated = false): OrderTerms {
  return { case_no: CASE, order_version: updated ? 3 : 2, scheduling_version: updated ? 4 : 3,
    scheduling_generation: updated ? 2 : 1, client_finance_version: updated ? 5 : 4, payroll_version: updated ? 6 : 5,
    service_data_locked: false, terms: { planned_start_date: '2026-09-01', service_days: updated ? 3 : 2,
      service_hours_per_day: 8, requires_cooking: false, floor_fee_ntd: 0,
      service_time: { start_time: '09:00:00', end_time: '17:00:00', end_day_offset: 0 } } };
}
function pool(willingness: 'pending' | 'willing', latestEventId: number | null = null) {
  return { case_no: CASE, pool_id: 9, candidates: [{ id: 17, staff_id: 8, staff_name: '測試月嫂', status: 'active',
    willingness, reason: null, latest_willingness_event_id: latestEventId, information: { '1': null, '2': null } }] };
}
function TermsHarness({ onObserved }: { onObserved: () => void }) {
  const [query, setQuery] = useState(terms());
  return <OrderTermsMutationPanel caseNo={CASE} query={query} onObserved={() => { setQuery(terms(true)); onObserved(); }} />;
}
async function applyTerms() {
  fireEvent.change(screen.getByLabelText('服務天數'), { target: { value: '3' } });
  const reason = await screen.findByLabelText('條款變更原因');
  fireEvent.change(reason, { target: { value: '客戶確認延長一天。' } });
  fireEvent.click(screen.getByRole('button', { name: '儲存服務條件' }));
}

describe('實際 owner 元件只在正式回讀成立後通知外層', () => {
  beforeEach(() => {
    Object.values(mocks).forEach((mock) => mock.mockReset());
    mocks.termsPreview.mockResolvedValue({ before: terms().terms, after: terms(true).terms,
      order_version: 2, scheduling_version: 3, client_finance_version: 4, payroll_version: 5,
      requires_formal_apply: true, preview_fingerprint: 'a'.repeat(64) });
    mocks.termsApply.mockResolvedValue({ case_no: CASE, order_version: 3, scheduling_version: 4,
      client_finance_version: 5, payroll_version: 6, official_service_day_count: 3 });
    mocks.termsQuery.mockResolvedValue(terms(true));
    mocks.createWillingnessCommand.mockImplementation((caseNo, candidateId, willingness, reason) => ({
      caseNo, candidateId, willingness, reason, actor: 'operator-1', eventKey: 'owner-callback-willingness-key',
    }));
    mocks.willingness.mockResolvedValue({ status: 'recorded', event_id: 18 });
    mocks.assignment.mockResolvedValue({ case_no: CASE, assignments: [], scheduling_version: 4,
      scheduling_generation: 2, contracted_service_days: 3, service_hours_per_day: 8 });
    mocks.active.mockResolvedValue({
      planId: 51, status: 'proposed', activeLockId: null, planVersion: 1,
      segments: [{ segmentId: 71, sequence: 1, staffId: 8, assignedStartDate: '2026-09-01', assignedEndDate: '2026-09-02' }],
    });
    mocks.contact.mockResolvedValue({ plan: { id: 51, case_no: CASE, communication_version: 4, status: 'proposed', is_active: 1 },
      segments: [{ segment_id: 71, staff_id: 8, staff_name: '測試月嫂', willingness: 'willing' }],
      all_willing: true, customer_decision: 'pending', customer_profiles_status: null,
      customer_confirmation_status: null, customer_profiles_manual_confirmation: null });
    mocks.previewConfirmation.mockResolvedValue({
      case_no: CASE, plan_id: 51, expected_version: 4,
      order_information_1_ready: true, order_information_2_ready: true,
      weekly_service_ready: true, weekly_service_row_count: 1,
      special_leave_reminders: [],
      order_information_1: [{ segment_id: 71, staff_id: 8, staff_name: '測試月嫂', text: '訂單資訊－1',
        line_sections: [{ title: '服務安排', rows: [['約定開始日', '2026-09-01']] }] }],
      order_information_2: [{ segment_id: 71, staff_id: 8, staff_name: '測試月嫂', text: '訂單資訊－2',
        line_sections: [{ title: '照護需求', rows: [['每日服務時數', '8 小時']] }] }],
      weekly_service_rows: [{ serial_number: 1, staff_id: 8, staff_name: '測試月嫂', week_start_date: '2026-09-01', week_end_date: '2026-09-02', service_hours_per_day: 8, weekly_work_days: 2, weekly_hours: 16, special_leave_text: '' }],
      caregiver_web_profiles: [{ staff_id: 8, staff_name: '測試月嫂', admin_preview_url: '/api/v1/admin/staff-web-profile/8/preview' }],
      blockers: [], send_allowed: true,
    } satisfies CustomerConfirmationPreview);
  });

  it('條款 callback 帶動父查詢更新至同一已觀察版本，不抹去完成證據', async () => {
    const onObserved = vi.fn(); render(<TermsHarness onObserved={onObserved} />);
    await applyTerms();
    await screen.findByText('服務條件已儲存並重新讀取確認；合約服務 3 日。');
    expect(onObserved).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('服務天數')).toHaveValue(3);
  });

  it('條款回讀比 receipt 舊時不將舊版本當成完成', async () => {
    mocks.termsQuery.mockResolvedValue(terms());
    const onObserved = vi.fn(); render(<OrderTermsMutationPanel caseNo={CASE} query={terms()} onObserved={onObserved} />);
    await applyTerms(); await screen.findByText(/條款回讀案件識別或版本與收據不一致/);
    expect(onObserved).not.toHaveBeenCalled();
    expect(screen.queryByText(/服務條件已儲存並重新讀取確認/)).not.toBeInTheDocument();
  });

  it('候選意願需同案件同 candidate 的實際 readback，才通知外層', async () => {
    mocks.pool.mockResolvedValueOnce(pool('pending')).mockResolvedValue(pool('willing', 18));
    const onObserved = vi.fn(); render(<OrderCandidateContactStatusPanel caseNo={CASE} onObserved={onObserved} />);
    await screen.findByText('未設定 測試月嫂');
    fireEvent.click(screen.getByText('記錄電話或現場詢問結果'));
    fireEvent.click(await screen.findByRole('button', { name: '記錄 測試月嫂 願意' }));
    await screen.findByText('回覆已儲存。');
    expect(onObserved).toHaveBeenCalledTimes(1); expect(mocks.pool).toHaveBeenCalledTimes(2);
  });

  it('正式指派單純 GET 不刷新父頁形成迴圈，更換完成後的 GET 才通知', async () => {
    mocks.active.mockRejectedValue(new ApiHttpError(404, 'resource_not_found', '無媒合方案'));
    const onObserved = vi.fn(); render(<OrderAssignmentPlanPanel caseNo={CASE} onObserved={onObserved} />);
    await screen.findByRole('region', { name: `案件 ${CASE} 正式指派與排班回讀` });
    await waitFor(() => expect(mocks.assignment).toHaveBeenCalledTimes(1));
    expect(screen.queryByText('查看目前月嫂與排班明細')).not.toBeInTheDocument();
    expect(onObserved).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '服務前更換月嫂' }));
    fireEvent.click(screen.getByRole('button', { name: '模擬正式更換完成' }));
    await waitFor(() => expect(onObserved).toHaveBeenCalledTimes(1)); expect(mocks.assignment).toHaveBeenCalledTimes(2);
  });

  it('履歷命令已送出後卸載，晚回來的 receipt 不通知另一個畫面', async () => {
    let resolve!: (value: { intent_id: number; delivery_status: string }) => void;
    mocks.sendConfirmation.mockImplementation(() => new Promise((done) => { resolve = done; }));
    const onObserved = vi.fn(); const view = render(<OrderFormalRecommendationPanel caseNo={CASE} onObserved={onObserved} />);
    const send = await screen.findByRole('button', { name: '寄送確認資訊給客戶' });
    await waitFor(() => expect(send).toBeEnabled());
    expect(mocks.sendConfirmation).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('調整寄送訊息'));
    fireEvent.change(await screen.findByLabelText('方案 51 確認資訊備註'), { target: { value: '人工核對履歷。' } });
    await waitFor(() => expect(screen.getByRole('button', { name: '寄送確認資訊給客戶' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '寄送確認資訊給客戶' }));
    await waitFor(() => expect(mocks.sendConfirmation).toHaveBeenCalledTimes(1));
    view.unmount();
    await act(async () => { resolve({ intent_id: 81, delivery_status: 'pending' }); });
    expect(onObserved).not.toHaveBeenCalled(); expect(mocks.sendConfirmation).toHaveBeenCalledTimes(1);
  });
});
