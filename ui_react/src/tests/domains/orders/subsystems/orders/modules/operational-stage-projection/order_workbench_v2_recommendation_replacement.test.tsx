import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrderRecommendationReplacementPanel } from '../../../../../../../components/OrderRecommendationReplacementPanel';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import type { FormalPlanContactState } from '../../../../../../../api/scheduling/matching_plan_communication_client';

const mocks = vi.hoisted(() => ({ rematchPreview: vi.fn(), rematchApply: vi.fn(), rematchResult: vi.fn(), assignment: vi.fn(), terms: vi.fn(), pool: vi.fn(), queryPlan: vi.fn(), contact: vi.fn(), previewRelease: vi.fn(), release: vi.fn(), cancel: vi.fn(), create: vi.fn(), receipt: vi.fn() }));
vi.mock('../../../../../../../components/ServiceBeforeReplacementActions', () => ({ ServiceBeforeReplacementActions: ({ initialScenario }: { initialScenario: string }) => <p>服務前更換月嫂 {initialScenario}</p> }));
vi.mock('../../../../../../../api/orders/service_before_rematch_client', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../../../../api/orders/service_before_rematch_client')>(),
  serviceBeforeRematchClient: { preview: mocks.rematchPreview, apply: mocks.rematchApply, result: mocks.rematchResult },
}));
vi.mock('../../../../../../../api/staff_directory/staff_directory_client', async importOriginal => ({
  ...await importOriginal<typeof import('../../../../../../../api/staff_directory/staff_directory_client')>(),
  loadActiveStaffIds: vi.fn(async () => new Set([1, 2, 3])),
}));
vi.mock('../../../../../../../api/orders/order_query_client', () => ({ ordersQueryClient: { getAssignmentPlan: mocks.assignment, getOrderTerms: mocks.terms } }));
vi.mock('../../../../../../../api/scheduling/candidate_contact_pool_client', () => ({ candidateContactPoolClient: { query: mocks.pool } }));
vi.mock('../../../../../../../api/scheduling/waiting_deposit_lock_client', () => ({ waitingDepositLockClient: { queryPlan: mocks.queryPlan, previewRelease: mocks.previewRelease, release: mocks.release } }));
vi.mock('../../../../../../../api/scheduling/matching_plan_communication_client', () => ({ matchingPlanCommunicationClient: { queryContactState: mocks.contact, cancelRecommendation: mocks.cancel } }));
vi.mock('../../../../../../../api/scheduling/matching_candidate_workflow_client', () => ({ matchingCandidateWorkflowClient: { createSingleCaregiverPlan: mocks.create, createMatchingPlan: mocks.create, queryMatchingPlanReceipt: mocks.receipt } }));
const CASE = 'RECOMMEND-TEST';
const contact: FormalPlanContactState = { plan: { id: 51, case_no: CASE, status: 'proposed', communication_version: 4, is_active: 1 }, segments: [{ segment_id: 71, staff_id: 1, staff_name: '月嫂甲', willingness: 'willing' }], all_willing: true, customer_decision: 'accepted', customer_profiles_status: null, customer_profiles_manual_confirmation: null };
const plan = { planId: 51, status: 'proposed', activeLockId: null, planVersion: 1, segments: [{ segmentId: 71, sequence: 1, staffId: 1, assignedStartDate: '2026-11-16', assignedEndDate: '2026-11-20' }] };
let active: boolean;
let created: boolean;
const onObserved = vi.fn();
const onReplacementStarted = vi.fn();
function mount(lock = false, onOpenCandidates?: () => void) { return render(<OrderRecommendationReplacementPanel caseNo={CASE} plan={{ ...plan, activeLockId: lock ? 88 : null }} contact={contact} onObserved={onObserved} onReplacementStarted={onReplacementStarted} onOpenCandidates={onOpenCandidates} onClose={vi.fn()} onEditStateChange={vi.fn()} />); }
async function preview() {
  fireEvent.click(await screen.findByRole('radio', { name: /月嫂乙/ }));
  fireEvent.change(screen.getByLabelText('換人原因（選填）'), { target: { value: '客戶要求換人' } });
  fireEvent.click(screen.getByRole('button', { name: '儲存更換' }));
  expect(screen.queryByRole('checkbox', { name: '我已確認換人原因及影響' })).not.toBeInTheDocument();
}
describe('推薦頁更換人員沿用原正式操作及收據', () => {
  it('offers a working candidate repair entry when there is no willing successor', async () => {
    const onOpenCandidates = vi.fn();
    mocks.pool.mockResolvedValue({ case_no: CASE, candidates: [] });
    mount(false, onOpenCandidates);
    fireEvent.click(await screen.findByRole('button', { name: '前往尋找月嫂與詢問意願' }));
    expect(onOpenCandidates).toHaveBeenCalledOnce();
    expect(mocks.cancel).not.toHaveBeenCalled();
    expect(mocks.create).not.toHaveBeenCalled();
  });
  beforeEach(() => {
    Object.values(mocks).forEach(mock => mock.mockReset());
    orderMutationFlowStore.clearAll(); onObserved.mockReset(); onReplacementStarted.mockReset(); active = true; created = false;
    vi.spyOn(sessionClient, 'getUser').mockReturnValue({ username: 'operator' } as never);
    mocks.assignment.mockResolvedValue({ case_no: CASE, service_started: false, assignments: [] });
    mocks.terms.mockResolvedValue({ case_no: CASE, scheduling_generation: 1, matching_plan_sync: { expected_service_dates: ['2026-11-16', '2026-11-20'], matching_service_dates: ['2026-11-16', '2026-11-20'] } });
    mocks.pool.mockResolvedValue({ case_no: CASE, candidates: [
      { id: 1, staff_id: 1, staff_name: '月嫂甲', status: 'active', willingness: 'willing' },
      { id: 2, staff_id: 2, staff_name: '月嫂乙', status: 'active', willingness: 'willing' },
      { id: 3, staff_id: 3, staff_name: '月嫂丙', status: 'active', willingness: 'unwilling' },
    ].map(row => ({ ...row, service_start_date: '2026-11-16', service_end_date: '2026-11-20' })) });
    mocks.queryPlan.mockImplementation(async () => {
      if (!active) throw new ApiHttpError(404, 'not_found', '無有效方案');
      return created ? { ...plan, planId: 52, segments: [{ ...plan.segments[0], staffId: 2 }] } : plan;
    });
    mocks.contact.mockResolvedValue(contact);
    mocks.rematchPreview.mockResolvedValue({ case_no: CASE, fingerprint: 'preview', order_version: 1, signed_document_count: 0 });
    mocks.cancel.mockImplementation(async () => { active = false; return { status: 'cancelled', event_id: 19 }; });
    mocks.receipt.mockRejectedValue(new ApiHttpError(404, 'not_found', '無原回條'));
    mocks.create.mockImplementation(async command => { active = true; created = true; return { plan_id: 52, case_no: CASE, version: 1, status: 'proposed', result: 'created', actor: command.actor, as_of: command.asOf, event_key: command.key, command_fingerprint: 'a'.repeat(64), replayed: false, segments: command.segments.map((segment: { staff_id: number; start_date: string; end_date: string }, index: number) => ({ segment_order: index + 1, staff_id: segment.staff_id, assigned_start_date: segment.start_date, assigned_end_date: segment.end_date })) }; });
  });

  it('撤銷 proposed 不要求接任者，回讀無有效方案後返回重選', async () => {
    mocks.pool.mockResolvedValue({ case_no: CASE, candidates: [] });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.change(screen.getByLabelText('撤銷原因（選填）'), { target: { value: '重新規劃' } });
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    await waitFor(() => expect(onReplacementStarted).toHaveBeenCalledOnce());
    expect(mocks.release).not.toHaveBeenCalled();
    expect(mocks.create).not.toHaveBeenCalled();
    expect(mocks.cancel).toHaveBeenCalledWith(CASE, 51, 4, '重新規劃', expect.any(String), 'operator');
  });
  it('以最新服務日期篩選並建立單月嫂方案', async () => {
    mocks.terms.mockResolvedValue({ case_no: CASE, matching_plan_sync: { expected_service_dates: ['2026-11-17', '2026-11-21'], matching_service_dates: ['2026-11-16', '2026-11-20'] } });
    mocks.pool.mockResolvedValue({ case_no: CASE, candidates: [
      { id: 2, staff_id: 2, staff_name: '月嫂乙', status: 'active', willingness: 'willing', service_start_date: '2026-11-16', service_end_date: '2026-11-20' },
      { id: 3, staff_id: 3, staff_name: '月嫂丙', status: 'active', willingness: 'willing', service_start_date: '2026-11-17', service_end_date: '2026-11-21' },
    ]});
    mount();
    fireEvent.click(await screen.findByRole('radio', { name: /月嫂丙/ }));
    expect(screen.queryByRole('radio', { name: /月嫂乙/ })).not.toBeInTheDocument();
    expect(screen.getByText(/案件服務期間已變更為 2026-11-17 ～ 2026-11-21/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '儲存更換' }));
    await waitFor(() => expect(mocks.create).toHaveBeenCalledWith(expect.objectContaining({ segments: [{ staff_id: 3, start_date: '2026-11-17', end_date: '2026-11-21' }] })));
  });


  it('有等待訂金鎖的撤銷重試保留 release/cancel 兩個獨立 key，釋放成功不重送', async () => {
    let locked = true;
    mocks.queryPlan.mockImplementation(async () => {
      if (!active) throw new ApiHttpError(404, 'not_found', '無有效方案');
      return { ...plan, status: locked ? 'accepted' : 'proposed', activeLockId: locked ? 88 : null };
    });
    mocks.previewRelease.mockResolvedValue({ apply_allowed: true, blockers: [], case_no: CASE, plan_id: 51, lock_id: 88, preview_fingerprint: 'a'.repeat(64) });
    mocks.release.mockRejectedValueOnce(new Error('釋放回應逾時')).mockImplementation(async () => { locked = false; return { case_no: CASE, plan_id: 51, lock_id: 88, lock_status: 'released' }; });
    mocks.cancel.mockRejectedValueOnce(new Error('撤銷回應逾時'));
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    fireEvent.click(await screen.findByRole('button', { name: '重新確認原換人操作' }));
    await screen.findByText('撤銷回應逾時');
    const original = orderMutationFlowStore.getRecommendationReplacement(CASE)!.command;
    fireEvent.click(screen.getByRole('button', { name: '重新確認原換人操作' }));
    await waitFor(() => expect(onReplacementStarted).toHaveBeenCalledOnce());
    expect(mocks.release.mock.calls).toHaveLength(2);
    expect(mocks.release.mock.calls[0]).toEqual(mocks.release.mock.calls[1]);
    expect(mocks.cancel.mock.calls[0]).toEqual(mocks.cancel.mock.calls[1]);
    expect(original.releaseKey).not.toBe(original.cancelKey);
    expect(mocks.create).not.toHaveBeenCalled();
  });
  it('撤銷回應遺失但已有 404 時不重送原撤銷', async () => {
    mocks.cancel.mockImplementationOnce(async () => { active = false; throw new Error('撤銷回應遺失'); });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    fireEvent.click(await screen.findByRole('button', { name: '重新確認原換人操作' }));
    await waitFor(() => expect(onReplacementStarted).toHaveBeenCalledOnce());
    expect(mocks.cancel).toHaveBeenCalledTimes(1);
  });
  it.each(['deposit_not_zero', 'deposit_receipt_unconfirmed'])('訂金保護 %s 無指派時直接顯示服務前重新媒合預覽', async code => {
    mocks.previewRelease.mockResolvedValue({ apply_allowed: false, blockers: [code], case_no: CASE, plan_id: 51, lock_id: 88 });
    mount(true);
    expect(await screen.findByRole('button', { name: '確認換人' })).toBeInTheDocument();
    expect(screen.queryByText('服務前更換月嫂 R-04')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(code === 'deposit_not_zero' ? '已有已核銷訂金' : '訂金狀態尚未確認');
    expect(screen.queryByRole('button', { name: '儲存更換' })).not.toBeInTheDocument();
    expect(mocks.release).not.toHaveBeenCalled();
  });
  it('未證實已收到訂金的 typed exception 也導向服務前重新媒合，並正確提示', async () => {
    mocks.previewRelease.mockRejectedValue(new ApiHttpError(422, 'deposit_receipt_unconfirmed', '尚未確認未收'));
    mount(true);
    expect(await screen.findByRole('button', { name: '確認換人' })).toBeInTheDocument();
    expect(screen.queryByText('服務前更換月嫂 R-04')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('訂金狀態尚未確認');
  });
  it.each([0, 1])('等待訂金、無正式指派且 schedule generation=%s，以既有服務前 rematch 預覽和回條安全接續', async generation => {
    mocks.terms.mockResolvedValue({ case_no: CASE, scheduling_generation: generation, matching_plan_sync: { expected_service_dates: ['2026-11-16', '2026-11-20'] } });
    mocks.previewRelease.mockResolvedValue({ apply_allowed: false, blockers: ['deposit_not_zero'], case_no: CASE, plan_id: 51, lock_id: 88 });
    mocks.rematchPreview.mockResolvedValue({ case_no: CASE, fingerprint: 'preview', order_version: 1, signed_document_count: 0 });
    mocks.rematchApply.mockResolvedValue({ case_no: CASE, status: 'applied', operation_key: 'rematch', file_cleanup: 'complete' });
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '確認換人' }));
    await waitFor(() => expect(onReplacementStarted).toHaveBeenCalledOnce());
    expect(mocks.rematchPreview).toHaveBeenCalledTimes(1);
    expect(mocks.rematchApply).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('服務前更換月嫂 R-04')).not.toBeInTheDocument();
    expect(mocks.cancel).not.toHaveBeenCalled();
  });

  it('已成功釋放後撤銷被新收到訂金阻擋，回讀同一方案已無鎖後改受控 rematch，不重送', async () => {
    let locked = true;
    mocks.queryPlan.mockImplementation(async () => ({ ...plan, activeLockId: locked ? 88 : null }));
    mocks.previewRelease.mockResolvedValue({ apply_allowed: true, blockers: [], case_no: CASE, plan_id: 51, lock_id: 88, preview_fingerprint: 'a'.repeat(64) });
    mocks.release.mockImplementation(async () => { locked = false; return { case_no: CASE, plan_id: 51, lock_id: 88, lock_status: 'released' }; });
    mocks.cancel.mockRejectedValue(new ApiHttpError(409, 'deposit_not_zero', '已收到訂金'));
    mocks.rematchPreview.mockResolvedValue({ case_no: CASE, fingerprint: 'preview', order_version: 1, signed_document_count: 0 });
    mocks.rematchApply.mockResolvedValue({ case_no: CASE, status: 'applied', operation_key: 'rematch', file_cleanup: 'complete' });
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    expect(await screen.findByText(/原輪次沒有簽回文件/)).toBeInTheDocument();
    expect(mocks.rematchPreview).toHaveBeenCalledWith(CASE, expect.any(AbortSignal), true);
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)).toBeUndefined();
    fireEvent.click(screen.getByRole('button', { name: '確認換人' }));
    await waitFor(() => expect(onReplacementStarted).toHaveBeenCalledOnce());
    expect(mocks.release).toHaveBeenCalledTimes(1);
    expect(mocks.cancel).toHaveBeenCalledTimes(1);
    expect(mocks.rematchApply).toHaveBeenCalledTimes(1);
    expect(mocks.rematchApply).toHaveBeenCalledWith(expect.any(Object), expect.any(Object), true);
  });

  it('已釋放後進受控重新媒合若發現晚到簽回，不顯示刪除文件或確認操作', async () => {
    let locked = true;
    mocks.queryPlan.mockImplementation(async () => ({ ...plan, activeLockId: locked ? 88 : null }));
    mocks.previewRelease.mockResolvedValue({ apply_allowed: true, blockers: [], case_no: CASE, plan_id: 51, lock_id: 88, preview_fingerprint: 'a'.repeat(64) });
    mocks.release.mockImplementation(async () => { locked = false; return { case_no: CASE, plan_id: 51, lock_id: 88, lock_status: 'released' }; });
    mocks.cancel.mockRejectedValue(new ApiHttpError(409, 'deposit_not_zero', '已收到訂金'));
    mocks.rematchPreview.mockResolvedValue({ case_no: CASE, fingerprint: 'preview', order_version: 1, signed_document_count: 2 });
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/簽署|簽回|承諾/);
    expect(screen.queryByRole('button', { name: '確認換人' })).not.toBeInTheDocument();
    expect(screen.queryByText(/永久刪除原輪次/)).not.toBeInTheDocument();
    expect(mocks.rematchApply).not.toHaveBeenCalled();
    expect(mocks.release).toHaveBeenCalledOnce();
    expect(mocks.cancel).toHaveBeenCalledOnce();
  });


  it.each([
    ['service_before_rematch_signing_protected', '已有正式簽署或服務承諾'],
    ['service_before_rematch_assignment_present', '已有正式指派'],
    ['service_before_rematch_recommendation_unavailable', '已無適用的原推薦方案'],
  ])('預覽後發生 %s 時正式送出仍限定未簽署且明確拒絕，沒有 fallback', async (code, expected) => {
    mocks.previewRelease.mockResolvedValue({ apply_allowed: false, blockers: ['deposit_not_zero'], case_no: CASE, plan_id: 51, lock_id: 88 });
    mocks.rematchApply.mockRejectedValue(new ApiHttpError(409, code, 'typed'));
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '確認換人' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(expected);
    expect(mocks.rematchApply).toHaveBeenCalledWith(expect.any(Object), expect.any(Object), true);
    expect(mocks.rematchApply).toHaveBeenCalledTimes(1);
    expect(onReplacementStarted).not.toHaveBeenCalled();
    expect(mocks.cancel).not.toHaveBeenCalled();
    expect(mocks.release).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: '確認換人' })).not.toBeInTheDocument();
  });
  it('限定未簽署重新媒合的結果未明時僅查原命令收據，不重送或改 mode', async () => {
    mocks.previewRelease.mockResolvedValue({ apply_allowed: false, blockers: ['deposit_not_zero'], case_no: CASE, plan_id: 51, lock_id: 88 });
    mocks.rematchApply.mockRejectedValue(new ApiHttpError(409, 'temporarily_retryable', '暫時錯誤', true));
    mocks.rematchResult.mockImplementation(async (_case, command) => ({ case_no: CASE, status: 'replayed', operation_key: command.idempotencyKey, file_cleanup: 'complete' }));
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '確認換人' }));
    fireEvent.click(await screen.findByRole('button', { name: '查核原操作' }));
    await waitFor(() => expect(onReplacementStarted).toHaveBeenCalledOnce());
    expect(mocks.rematchApply).toHaveBeenCalledTimes(1);
    expect(mocks.rematchResult).toHaveBeenCalledWith(CASE, mocks.rematchApply.mock.calls[0][1]);
  });

  it('訂金明確拒絕後回讀斷線只重讀狀態、不重送舊取消或釋放', async () => {
    let locked = true;
    let rejected = false;
    let firstRead = true;
    mocks.queryPlan.mockImplementation(async () => {
      if (rejected && firstRead) { firstRead = false; throw new Error('回讀中斷'); }
      return { ...plan, activeLockId: locked ? 88 : null };
    });
    mocks.previewRelease.mockResolvedValue({ apply_allowed: true, blockers: [], case_no: CASE, plan_id: 51, lock_id: 88, preview_fingerprint: 'a'.repeat(64) });
    mocks.release.mockImplementation(async () => { locked = false; return { case_no: CASE, plan_id: 51, lock_id: 88, lock_status: 'released' }; });
    mocks.cancel.mockImplementation(async () => { rejected = true; throw new ApiHttpError(409, 'deposit_receipt_unconfirmed', '訂金需核對'); });
    mocks.rematchPreview.mockResolvedValue({ case_no: CASE, fingerprint: 'preview', order_version: 1, signed_document_count: 0 });
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    await screen.findByText('回讀中斷');
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)?.released).toBe(true);
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)?.releaseReceipt).toMatchObject({ lock_id: 88, lock_status: 'released' });
    fireEvent.click(screen.getByRole('button', { name: '重新讀取服務前換人' }));
    await screen.findByRole('button', { name: '確認換人' });
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)).toBeUndefined();
    expect(mocks.release).toHaveBeenCalledTimes(1);
    expect(mocks.cancel).toHaveBeenCalledTimes(1);
    expect(mocks.rematchApply).not.toHaveBeenCalled();
  });


  it('訂金受保護的回讀待回應時切換登入範圍，不得開啟新範圍的重新媒合', async () => {
    let locked = true;
    let rejected = false;
    let finishRead!: (value: unknown) => void;
    mocks.queryPlan.mockImplementation(async () => {
      if (rejected) return new Promise(resolve => { finishRead = resolve; });
      return { ...plan, activeLockId: locked ? 88 : null };
    });
    mocks.previewRelease.mockResolvedValue({ apply_allowed: true, blockers: [], case_no: CASE, plan_id: 51, lock_id: 88, preview_fingerprint: 'a'.repeat(64) });
    mocks.release.mockImplementation(async () => { locked = false; return { case_no: CASE, plan_id: 51, lock_id: 88, lock_status: 'released' }; });
    mocks.cancel.mockImplementation(async () => { rejected = true; throw new ApiHttpError(409, 'deposit_not_zero', '已收到訂金'); });
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    await waitFor(() => expect(orderMutationFlowStore.getRecommendationReplacement(CASE)?.stage).toBe('deposit_protected'));
    act(() => sessionClient.setSession('scope-changed-rematch', null));
    await act(async () => { finishRead({ ...plan, activeLockId: null }); });
    expect(mocks.rematchPreview).not.toHaveBeenCalled();
    expect(mocks.cancel).toHaveBeenCalledTimes(1);
    expect(mocks.release).toHaveBeenCalledTimes(1);
    act(() => sessionClient.setSession(null, null));
  });
  it('撤銷 guard 同時含簽署與訂金時，優先呈現簽署拒絕且不進重新媒合', async () => {
    let locked = true;
    mocks.queryPlan.mockImplementation(async () => ({ ...plan, activeLockId: locked ? 88 : null }));
    mocks.previewRelease.mockResolvedValue({ apply_allowed: true, blockers: [], case_no: CASE, plan_id: 51, lock_id: 88, preview_fingerprint: 'a'.repeat(64) });
    mocks.release.mockImplementation(async () => { locked = false; return { case_no: CASE, plan_id: 51, lock_id: 88, lock_status: 'released' }; });
    mocks.cancel.mockRejectedValue(new ApiHttpError(409, 'deposit_not_zero', '已收到訂金', false, { detail: { error: {
      category: 'domain_blocked', code: 'deposit_not_zero', message: '已收到訂金', field_errors: [], domain_blockers: ['deposit_not_zero', 'recommendation_signing_or_commitment_locked'],
      retryable: false, correlation_id: 'test', current_version: null,
    } } }));
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('已有正式簽署或服務承諾');
    expect(mocks.rematchPreview).not.toHaveBeenCalled();
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)?.released).toBe(true);
  });

  it('需要重新確認日期時不將新建議覆寫原確認版，仍可明確撤銷', async () => {
    mocks.terms.mockResolvedValue({ case_no: CASE, scheduling_generation: 1, matching_plan_sync: { requires_date_reconfirmation: true, expected_service_dates: ['2026-11-17', '2026-11-21'], matching_service_dates: ['2026-11-16', '2026-11-20'] } });
    mount();
    await screen.findByText(/案件服務日期需重新確認/);
    expect(screen.queryByRole('radio')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存更換' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' })).toBeEnabled();
    expect(mocks.cancel).not.toHaveBeenCalled();
  });
  it('舊區段仍已送簽時須顯示真正阻擋原因，沒有撤銷或換人旁路', async () => {
    mocks.terms.mockResolvedValue({ case_no: CASE, scheduling_generation: 1, matching_plan_sync: { expected_service_dates: ['2026-11-17', '2026-11-21'], matching_service_dates: ['2026-11-16', '2026-11-20'], reason_code: 'signing_or_commitment_locked', reason: '已進入外部簽署，請先核對契約' } });
    mount();
    await screen.findByText('已進入外部簽署，請先核對契約');
    expect(screen.queryByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存更換' })).toBeDisabled();
    expect(mocks.cancel).not.toHaveBeenCalled();
  });
  it('查詢期間登入範圍改變後，禁止異動原案件', async () => {
    const getUser = vi.spyOn(sessionClient, 'getUser');
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    getUser.mockReturnValue(null);
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    await screen.findByText('請先登入。');
    expect(mocks.cancel).not.toHaveBeenCalled();
  });


  it('同時出現訂金與簽署 blocker 不將案件誤分流成可直接換人', async () => {
    mocks.previewRelease.mockResolvedValue({ apply_allowed: false, blockers: ['deposit_not_zero', 'recommendation_signing_or_commitment_locked'], case_no: CASE, plan_id: 51, lock_id: 88 });
    mount(true);
    expect(await screen.findByRole('alert')).toHaveTextContent('已有正式簽署或服務承諾');
    expect(screen.queryByText('服務前更換月嫂 R-04')).not.toBeInTheDocument();
    expect(mocks.release).not.toHaveBeenCalled();
  });
  it('登入範圍在釋放回應前切換時不續送撤銷、不讓新範圍讀舊命令', async () => {
    mocks.queryPlan.mockResolvedValue({ ...plan, activeLockId: 88 });
    mocks.previewRelease.mockResolvedValue({ apply_allowed: true, blockers: [], case_no: CASE, plan_id: 51, lock_id: 88, preview_fingerprint: 'a'.repeat(64) });
    let releaseRespond!: (receipt: unknown) => void;
    mocks.release.mockImplementation(() => new Promise(resolve => { releaseRespond = resolve; }));
    mount(true);
    fireEvent.click(await screen.findByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' }));
    fireEvent.click(screen.getByRole('button', { name: '確認撤銷目前方案' }));
    await waitFor(() => expect(mocks.release).toHaveBeenCalledTimes(1));
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)).toBeDefined();
    act(() => sessionClient.setSession('scope-changed-test', null));
    await act(async () => { releaseRespond({ case_no: CASE, plan_id: 51, lock_id: 88, lock_status: 'released' }); });
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)).toBeUndefined();
    expect(mocks.cancel).not.toHaveBeenCalled();
    act(() => sessionClient.setSession(null, null));
  });
  it('多月嫂總期間改變不沿用錯位原區段，提示撤銷重配', async () => {
    mocks.terms.mockResolvedValue({ case_no: CASE, scheduling_generation: 1, matching_plan_sync: { expected_service_dates: ['2026-11-16', '2026-11-18', '2026-11-21'], matching_service_dates: ['2026-11-16', '2026-11-18', '2026-11-19', '2026-11-20'] } });
    const multiPlan = { ...plan, segments: [
      { ...plan.segments[0], assignedEndDate: '2026-11-18' },
      { segmentId: 72, sequence: 2, staffId: 3, assignedStartDate: '2026-11-19', assignedEndDate: '2026-11-20' },
    ] };
    render(<OrderRecommendationReplacementPanel caseNo={CASE} plan={multiPlan} contact={contact} onObserved={onObserved} onReplacementStarted={onReplacementStarted} onClose={vi.fn()} onEditStateChange={vi.fn()} />);
    await screen.findByText(/案件總期間已變更/);
    expect(screen.getByRole('button', { name: '儲存更換' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '撤銷目前方案（退回重選／改多月嫂）' })).toBeEnabled();
    expect(mocks.cancel).not.toHaveBeenCalled();
  });

  it('只有願意的新月嫂可選，換人原因選填，未儲存不自動異動', async () => {
    mount();
    fireEvent.click(await screen.findByRole('radio', { name: /月嫂乙/ }));
    expect(screen.queryByRole('radio', { name: /月嫂丙/ })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('聯繫紀錄或更換依據')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存更換' })).toBeEnabled();
    fireEvent.change(screen.getByLabelText('換人原因（選填）'), { target: { value: '   ' } });
    expect(screen.getByRole('button', { name: '儲存更換' })).toBeEnabled();
    expect(mocks.cancel).not.toHaveBeenCalled();
  });
  it('確定取消原方案後才建立新推薦，成功回讀原命令人員與日期後通知父頁', async () => {
    mount(); await preview();
    await waitFor(() => expect(onObserved).toHaveBeenCalledTimes(1));
    expect(mocks.cancel).toHaveBeenCalledTimes(1); expect(mocks.create).toHaveBeenCalledTimes(1);
    expect(mocks.create).toHaveBeenCalledWith(expect.objectContaining({ actor: 'operator', segments: [{ staff_id: 2, start_date: '2026-11-16', end_date: '2026-11-20' }] }));
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)).toBeUndefined();
  });
  it('取消結果未知時保留原操作與原因，使用相同 key 對帳後再接續', async () => {
    mocks.cancel.mockRejectedValueOnce(new Error('回應中斷'));
    mount(); await preview();
    const retry = await screen.findByRole('button', { name: '重新確認原換人操作' });
    expect(mocks.create).not.toHaveBeenCalled();
    const original = orderMutationFlowStore.getRecommendationReplacement(CASE)!.command;
    fireEvent.click(retry);
    await waitFor(() => expect(onObserved).toHaveBeenCalledOnce());
    expect(mocks.cancel.mock.calls[0]).toEqual(mocks.cancel.mock.calls[1]);
    expect(mocks.create).toHaveBeenCalledWith(expect.objectContaining({ key: original.createKey, segments: original.segments }));
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)).toBeUndefined();
  });
  it('預覽後正式指派有變更時拒絕推薦取消，不旁路成一般重新推薦', async () => {
    mocks.assignment.mockResolvedValueOnce({ case_no: CASE, service_started: false, assignments: [] }).mockResolvedValue({ case_no: CASE, service_started: false, assignments: [{ id: 1 }] });
    mount(); await screen.findByRole('radio', { name: /月嫂乙/ });
    fireEvent.click(screen.getByRole('radio', { name: /月嫂乙/ }));
    fireEvent.change(screen.getByLabelText('換人原因（選填）'), { target: { value: '換人' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存更換' }));
    await screen.findByText('本案已有正式指派，請重新查詢並接續正式換人或代班。');
    expect(mocks.cancel).not.toHaveBeenCalled(); expect(mocks.create).not.toHaveBeenCalled();
  });
  it('已有實際服務時只轉往代班，不能取消推薦或重寫已服務記錄', async () => {
    mocks.assignment.mockResolvedValue({ case_no: CASE, service_started: true, assignments: [{ id: 1 }] });
    mount();
    expect(await screen.findByRole('link', { name: '辦理臨時代班 →' })).toHaveAttribute('href', `#order-workbench-v2?case=${CASE}&work=service&staffing=upcoming`);
    expect(mocks.cancel).not.toHaveBeenCalled(); expect(mocks.create).not.toHaveBeenCalled();
  });
  it('原推薦已取消後重新開啟仍保留原命令，不重複取消即可接續建立', async () => {
    mocks.create.mockRejectedValueOnce(new Error('建立結果未明'));
    const first = mount(); await preview();
    await screen.findByRole('button', { name: '重新確認原換人操作' });
    const original = orderMutationFlowStore.getRecommendationReplacement(CASE)!.command;
    expect(original.originalPlan.planId).toBe(51);
    first.unmount(); mount();
    fireEvent.click(await screen.findByRole('button', { name: '重新確認原換人操作' }));
    await waitFor(() => expect(onObserved).toHaveBeenCalledTimes(1));
    expect(mocks.cancel).toHaveBeenCalledTimes(1);
    expect(mocks.create).toHaveBeenCalledWith(expect.objectContaining({ key: original.createKey }));
  });
  it('新推薦確定遭檔期衝突拒絕後，查明無收據及有效方案才返回改選', async () => {
    mocks.create.mockRejectedValue(new ApiHttpError(409, 'matching_plan_staff_occupancy_conflict', '11/16 已由其他案件保留'));
    mount(); await preview();
    fireEvent.click(await screen.findByRole('button', { name: '返回改選月嫂' }));
    await waitFor(() => expect(onReplacementStarted).toHaveBeenCalledOnce());
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)).toBeUndefined();
    expect(mocks.receipt).toHaveBeenCalledTimes(2);
    expect(mocks.cancel).toHaveBeenCalledTimes(1); expect(mocks.create).toHaveBeenCalledTimes(1);
  });
  it('改選查核失敗時保留原操作，不能清掉尚待確認的結果', async () => {
    mocks.create.mockRejectedValue(new ApiHttpError(409, 'matching_plan_staff_occupancy_conflict', '檔期衝突'));
    mount(); await preview();
    const repair = await screen.findByRole('button', { name: '返回改選月嫂' });
    const original = orderMutationFlowStore.getRecommendationReplacement(CASE)!.command;
    mocks.receipt.mockRejectedValue(new Error('查詢中斷'));
    fireEvent.click(repair);
    await screen.findByText('查詢中斷');
    expect(onReplacementStarted).not.toHaveBeenCalled();
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)!.command).toEqual(original);
  });
  it('新推薦回應中斷時只允許以原操作查核，不提供改選入口', async () => {
    mocks.create.mockRejectedValue(new Error('回應中斷'));
    mount(); await preview();
    await screen.findByRole('button', { name: '重新確認原換人操作' });
    expect(screen.queryByRole('button', { name: '返回改選月嫂' })).not.toBeInTheDocument();
    expect(orderMutationFlowStore.getRecommendationReplacement(CASE)).toBeDefined();
  });
  it('已保留檔期沿用正式釋放預覽與回條，釋放失敗不取消原推薦', async () => {
    mocks.queryPlan.mockResolvedValue({ ...plan, activeLockId: 88 });
    mocks.previewRelease.mockResolvedValue({ apply_allowed: true, case_no: CASE, plan_id: 51, lock_id: 88, preview_fingerprint: 'a'.repeat(64) });
    mocks.release.mockRejectedValue(new ApiHttpError(409, 'conflict', '訂金狀態已變更'));
    mount(true); await preview();
    await screen.findByText('訂金狀態已變更');
    expect(mocks.release).toHaveBeenCalledWith(CASE, 51, 88, 'a'.repeat(64), '客戶要求換人', expect.any(String), 'operator');
    expect(mocks.cancel).not.toHaveBeenCalled(); expect(mocks.create).not.toHaveBeenCalled();
  });
});
