import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrderWorkbenchV2Drawer } from '../../../../../../../components/OrderWorkbenchV2Drawer';

const mocks = vi.hoisted(() => ({
  core: vi.fn(), detail: vi.fn(), terms: vi.fn(), assignment: vi.fn(), substitute: vi.fn(),
  previewAttribution: vi.fn(), applyAttribution: vi.fn(),
}));
vi.mock('../../../../../../../api/orders/official_service_date_correction_client', async (importOriginal) => {
  const original = await importOriginal<typeof import('../../../../../../../api/orders/official_service_date_correction_client')>();
  return { ...original, officialServiceDateCorrectionClient: {
    ...original.officialServiceDateCorrectionClient,
    previewAttribution: mocks.previewAttribution, applyAttribution: mocks.applyAttribution,
  } };
});
vi.mock('../../../../../../../api/scheduling/service_start_client', async (importOriginal) => {
  const { serviceStartClient } = await importOriginal<typeof import('../../../../../../../api/scheduling/service_start_client')>();
  return { serviceStartClient: { ...serviceStartClient, detail: mocks.substitute } };
});
interface OperationProps { caseNo: string; label: string; onObserved?: () => void; onBusyChange?: (busy: boolean) => void }
function Operation({ label, onObserved, onBusyChange }: OperationProps) {
  const [draft, setDraft] = useState('');
  const [done, setDone] = useState(false);
  return <section aria-label={`操作面板 ${label}`}>
    <input aria-label="受控操作草稿" value={draft} onChange={(event) => setDraft(event.target.value)} />
    <button type="button" onClick={() => onBusyChange?.(true)}>模擬結果未明</button>
    <button type="button" onClick={() => { setDone(true); onBusyChange?.(false); onObserved?.(); }}>模擬收據與正式回讀完成</button>
    {done && <p>此面板已觀察完成</p>}
  </section>;
}
vi.mock('../../../../../../../components/OrderCancellationPanel', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../../../../../../components/OrderCancellationPanel')>(),
  OrderCancellationPanel: (props: Omit<OperationProps, 'label'>) => <Operation {...props} label="cancellation" />,
}));
vi.mock('../../../../../../../components/OrderControlledReopenPanel', () => ({ OrderControlledReopenPanel: (props: Omit<OperationProps, 'label'> & { startDisabled?: boolean }) => <section aria-label="操作面板 reopen"><button type="button" disabled={props.startDisabled}>重開訂單</button></section> }));
vi.mock('../../../../../../../components/OrderActualStartPanel', () => ({ OrderActualStartPanel: (props: Omit<OperationProps, 'label'>) => <Operation {...props} label="actual-start" /> }));
vi.mock('../../../../../../../components/OrderWorkbenchV2OwnerContext', () => ({ OrderWorkbenchV2OwnerContext: ({ revision }: { revision: number }) => <p>Owner context revision {revision}</p> }));
vi.mock('../../../../../../../components/OrderServiceCompletionActions', () => ({ OrderServiceCompletionActions: () => <p>正常完工操作入口</p> }));
vi.mock('../../../../../../../api/orders/order_core_stage_projection_client', () => ({ orderCoreStageProjectionClient: { getCoreStageTimelines: mocks.core } }));
vi.mock('../../../../../../../api/orders/order_query_client', () => ({ ordersQueryClient: { getOrderDetail: mocks.detail, getOrderTerms: mocks.terms, getAssignmentPlan: mocks.assignment } }));
vi.mock('../../../../../../../components/OrderServiceDatesPanel', () => ({ OrderServiceDatesPanel: ({ completedCorrection }: { completedCorrection?: boolean }) => <p>{completedCorrection ? '正式日期更正操作入口' : '日期操作入口'}</p> }));
vi.mock('../../../../../../../components/OrderAssignmentPlanPanel', () => ({ OrderAssignmentPlanPanel: () => <p>排班操作入口</p> }));
vi.mock('../../../../../../../components/OrderOfficialDateCorrectionPanel', () => ({ OrderOfficialDateCorrectionPanel: () => <p>正式日期更正操作入口</p> }));
const CASE = 'CASE-LIFECYCLE-DRAWER';
function page(cancelled = false) {
  return { items: [{ case_no: CASE, branch_type: cancelled ? 'cancelled' : 'normal',
    lifecycle_status: cancelled ? '訂單取消' : '服務中', core_stages: [],
    current_core_stage_code: cancelled ? null : 'formal_service', source_projection_digest: 'a'.repeat(64) }],
    stage_counts: {}, substatus_counts: {}, next_cursor: null, etag: 'b'.repeat(64) };
}

describe('Beta Drawer 受控操作整合與跨支線回讀', () => {
  beforeEach(() => {
    Object.values(mocks).forEach((mock) => mock.mockReset());
    mocks.core.mockResolvedValue(page());
    mocks.detail.mockResolvedValue({ case_no: CASE, client_name: '測試客戶', client_id: 1, order_status: '服務中', identity_status: null, actual_start_date: '2026-09-01' });
    mocks.terms.mockResolvedValue({ case_no: CASE, order_version: 1, scheduling_version: 1,
      terms: { planned_start_date: '2026-09-01', service_days: 20, service_hours_per_day: 8, requires_cooking: false, floor_fee_ntd: 0, service_time: { start_time: '08:00:00', end_time: '17:00:00', end_day_offset: 0 } } });
    mocks.assignment.mockResolvedValue({ case_no: CASE, assignments: [{
      assignment_id: 17, candidate_key: null, staff_id: 7, sequence: 1,
      assigned_start_date: '2026-09-01', assigned_end_date: '2026-09-01',
      official_service_dates: ['2026-09-01'], actual_hours: null, lineage_source_assignment_ids: [],
    }] });
  });

  it('同頁點擊待辦看板時沿用返回流程', async () => {
    const onClose = vi.fn();
    const view = render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" homeNavigationRequest={0} onClose={onClose} />);
    await screen.findByRole('heading', { name: '現行服務日期' });
    view.rerender(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" homeNavigationRequest={1} onClose={onClose} />);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('成立後未服務只有兩側帳務待辦入口，沒有服務辦理事項', async () => {
    const timeline = page();
    const item = timeline.items[0]!;
    mocks.core.mockResolvedValue({
      ...timeline,
      items: [{ ...item, lifecycle_status: '成立後未服務', current_core_stage_code: null, core_stages: [
        { code: 'client_settlement', status: 'blocked', blockers: [], warnings: [] },
        { code: 'staff_payout', status: 'blocked', blockers: [], warnings: [] },
      ] }],
    });
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    expect(await screen.findByText('成立後未服務')).toBeVisible();
    expect(screen.getByRole('link', { name: /辦理客戶退款或補收/ }))
      .toHaveAttribute('href', `#finance?tab=case-accounting&case_no=${CASE}&from=workbench&focus=client_settlement`);
    expect(screen.getByRole('link', { name: /辦理月嫂款項更正與結算/ }))
      .toHaveAttribute('href', `#finance?tab=case-accounting&case_no=${CASE}&from=workbench&focus=staff_payout`);
    expect(screen.queryByRole('complementary', { name: '案件辦理事項' })).not.toBeInTheDocument();
    expect(screen.queryByText('日期操作入口')).not.toBeInTheDocument();
    expect(screen.queryByText('排班操作入口')).not.toBeInTheDocument();
    expect(screen.queryByText('正常完工操作入口')).not.toBeInTheDocument();
  });

  it('待辦看板返回請求不卸載結果未明的操作，也不在解鎖後自動跳走', async () => {
    const onClose = vi.fn();
    const props = { caseNo: CASE, branchType: 'normal' as const, onClose };
    const view = render(<OrderWorkbenchV2Drawer {...props} homeNavigationRequest={0} />);
    fireEvent.click(await screen.findByRole('button', { name: '取消訂單' }));
    fireEvent.click(screen.getByRole('button', { name: '模擬結果未明' }));
    view.rerender(<OrderWorkbenchV2Drawer {...props} homeNavigationRequest={1} />);
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '模擬收據與正式回讀完成' }));
    fireEvent.click(screen.getByRole('button', { name: '返回案件處理' }));
    expect(onClose).not.toHaveBeenCalled();
    view.rerender(<OrderWorkbenchV2Drawer {...props} homeNavigationRequest={2} />);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it.each(['formal_service', 'service_completion', 'confirmed_service_dates'])(
    '在 %s 同頁顯示服務日期、排班結果與服務中換人入口', async (stage) => {
    const data = page();
    data.items[0]!.current_core_stage_code = stage;
    mocks.core.mockResolvedValue(data);
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    await screen.findByRole('heading', { name: '現行服務日期' });
    expect(screen.getByText('日期操作入口')).toBeVisible();
    expect(screen.getByText('排班操作入口')).toBeVisible();
    const related = within(screen.getByRole('region', { name: '服務安排相關操作' }));
    fireEvent.click(related.getByText('服務中換人', { selector: 'summary' }));
    expect(await related.findByRole('link', { name: /服務中換人/ })).toHaveAttribute(
      'href', `#scheduling?tab=handover&case_no=${CASE}&assignment_id=17`,
    );
    expect(screen.queryByRole('region', { name: '服務開始、延期與代班待辦' })).not.toBeInTheDocument();
    expect(mocks.substitute).not.toHaveBeenCalled();
    expect(screen.queryByRole('navigation', { name: '服務安排步驟' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '更正完工服務日期' })).not.toBeInTheDocument();
  });

  it('編輯既有多月嫂班表時收起現行服務日期與排班結果，返回後恢復原區塊', async () => {
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    const title = await screen.findByRole('heading', { name: '現行服務日期' });
    const assignmentPlan = screen.getByText('排班操作入口');
    const openEditor = screen.getByRole('button', { name: '多月嫂排班' });
    await waitFor(() => expect(openEditor).toBeEnabled());

    fireEvent.click(openEditor);

    expect(await screen.findByRole('region', { name: '多月嫂排班' })).toBeVisible();
    expect(title).not.toBeVisible();
    expect(assignmentPlan).not.toBeVisible();
    expect(screen.queryByRole('heading', { name: '現行服務日期' })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '返回服務安排' }));

    expect(screen.queryByRole('region', { name: '多月嫂排班' })).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '現行服務日期' })).toBe(title);
    expect(screen.getByText('排班操作入口')).toBe(assignmentPlan);
    expect(assignmentPlan).toBeVisible();
    expect(screen.queryByRole('region', { name: '服務開始、延期與代班待辦' })).not.toBeInTheDocument();
  });

  it('訂單成立已有兩位正式排班時直接顯示各自月曆，返回後回讀不重新開啟', async () => {
    const timeline = page();
    timeline.items[0]!.lifecycle_status = '訂單成立';
    mocks.core.mockResolvedValue(timeline);
    mocks.assignment.mockResolvedValue({ case_no: CASE, assignments: [
      { assignment_id: 17, staff_id: 7, official_service_dates: ['2099-09-01'] },
      { assignment_id: 18, staff_id: 8, official_service_dates: ['2099-09-02'] },
    ] });
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);

    expect(await screen.findByRole('region', { name: '多月嫂排班' })).toBeVisible();
    expect(screen.getAllByRole('group', { name: '服務日期月曆' })).toHaveLength(2);
    expect(screen.queryByRole('heading', { name: '現行服務日期' })).not.toBeInTheDocument();
    expect(mocks.previewAttribution).not.toHaveBeenCalled();
    expect(mocks.applyAttribution).not.toHaveBeenCalled();

    const back = screen.getByRole('button', { name: '返回服務安排' });
    await waitFor(() => expect(back).toBeEnabled());
    fireEvent.click(back);
    fireEvent.click(screen.getByRole('button', { name: '更正開始日並重排' }));
    fireEvent.click(screen.getByRole('button', { name: '模擬收據與正式回讀完成' }));

    await waitFor(() => expect(mocks.assignment).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole('heading', { name: '現行服務日期' })).toBeVisible();
    await waitFor(() => expect(screen.getByRole('button', { name: '多月嫂排班' })).toBeEnabled());
    expect(screen.queryByRole('region', { name: '多月嫂排班' })).not.toBeInTheDocument();
  });

  it('同案人力配置開啟後續排班，無須讀取待辦或送出異動', async () => {
    mocks.assignment.mockResolvedValue({ case_no: CASE, assignments: [{
      assignment_id: 17, candidate_key: null, staff_id: 7, sequence: 1,
      assigned_start_date: '2099-09-01', assigned_end_date: '2099-09-02',
      official_service_dates: ['2099-09-01', '2099-09-02'], actual_hours: null, lineage_source_assignment_ids: [],
    }] });
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" openUpcomingStaffing onClose={vi.fn()} />);
    expect(await screen.findByRole('region', { name: '多月嫂排班' })).toBeVisible();
    expect(screen.queryByText(/待代班日期/)).not.toBeInTheDocument();
    expect(mocks.substitute).not.toHaveBeenCalled();
    expect(mocks.previewAttribution).not.toHaveBeenCalled();
    expect(mocks.applyAttribution).not.toHaveBeenCalled();
  });

  it.each([
    ['取消訂單', 'cancellation'],
    ['更正開始日並重排', 'actual-start'],
  ])('%s 的明確入口能展開對應正式操作面板', async (entry, label) => {
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    const button = await screen.findByRole('button', { name: entry });
    await waitFor(() => expect(button).toBeEnabled());
    expect(screen.queryByLabelText('受控操作草稿')).not.toBeInTheDocument();
    fireEvent.click(button);
    expect(screen.getByRole('region', { name: `操作面板 ${label}` })).toBeInTheDocument();
  });

  it.each(['in_progress', 'completed'] as const)('完工日期更正依正式 lifecycle 開啟，不受 %s 看板分頁限制', async (scope) => {
    const data = page();
    data.items[0]!.lifecycle_status = '訂單完成';
    data.items[0]!.current_core_stage_code = null;
    mocks.core.mockResolvedValue(data);
    mocks.detail.mockResolvedValue({ case_no: CASE, client_name: '測試客戶', order_status: '訂單完成', actual_start_date: '2026-09-01' });
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" workbenchScope={scope} onClose={vi.fn()} />);
    await screen.findByRole('heading', { name: '服務完工' });
    const entry = screen.getByRole('button', { name: '更正完工服務日期' });
    await waitFor(() => expect(entry).toBeEnabled());
    expect(screen.queryByRole('button', { name: '更正開始日並重排' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '確認／更正實際開始日' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '取消訂單' })).not.toBeInTheDocument();
    fireEvent.click(entry);
    expect(screen.getByText('正式日期更正操作入口')).toBeVisible();
  });

  it('未完工案件只提供開始日異動，不提供完工日期更正', async () => {
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    await screen.findByRole('heading', { name: '現行服務日期' });
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    expect(screen.getByRole('button', { name: '更正開始日並重排' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: '更正完工服務日期' })).not.toBeInTheDocument();
  });

  it('尚無排班時仍可確認日期，開始日儲存使用上方日期工作區', async () => {
    mocks.assignment.mockResolvedValue({ case_no: CASE, assignments: [] });
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    await screen.findByRole('heading', { name: '設定服務日期' });
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    expect(screen.getByText('日期操作入口')).toBeVisible();
    expect(screen.queryByRole('button', { name: '確認／更正實際開始日' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '更正開始日並重排' })).not.toBeInTheDocument();
  });

  it('實際開始日面板展開後移除無作用的重複入口', async () => {
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    const entry = await screen.findByRole('button', { name: '更正開始日並重排' });
    await waitFor(() => expect(entry).toBeEnabled());
    fireEvent.click(entry);
    expect(screen.getByRole('region', { name: '操作面板 actual-start' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '更正開始日並重排' })).not.toBeInTheDocument();
  });

  it('一般與取消工作台均不掛載客戶名冊擁有的受控重開入口', async () => {
    const normal = render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    await waitFor(() => expect(mocks.core).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('region', { name: '操作面板 reopen' })).not.toBeInTheDocument();
    normal.unmount();

    mocks.core.mockResolvedValue(page(true));
    mocks.detail.mockResolvedValue({ case_no: CASE, client_name: '測試客戶', client_id: 1, order_status: '訂單取消', identity_status: null, actual_start_date: '2026-09-01' });
    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="cancelled" onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    await waitFor(() => expect(mocks.core).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('button', { name: '更正完工服務日期' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '更正開始日並重排' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '重開訂單' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: '操作面板 reopen' })).not.toBeInTheDocument();
  });

  it('結果未明時 close／Escape／backdrop 皆不卸載，不能切換到其他受控操作', async () => {
    const onClose = vi.fn();
    const view = render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={onClose} />);
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    const entry = await screen.findByRole('button', { name: '取消訂單' });
    await waitFor(() => expect(entry).toBeEnabled()); fireEvent.click(entry);
    fireEvent.click(screen.getByRole('button', { name: '模擬結果未明' }));
    const close = screen.getByRole('button', { name: '← 返回待辦看板' });
    expect(close).toBeDisabled();
    expect(screen.getByRole('button', { name: '返回案件處理' })).toBeDisabled();
    fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }));
    fireEvent.click(close); fireEvent.keyDown(document, { key: 'Escape' });
    expect(view.container.querySelector('.order-v2-drawer-backdrop')).toBeNull();
    expect(onClose).not.toHaveBeenCalled(); expect(screen.getByRole('region', { name: '操作面板 cancellation' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '模擬收據與正式回讀完成' }));
    fireEvent.click(screen.getByRole('button', { name: '返回案件處理' }));
    await waitFor(() => expect(close).toBeEnabled());
    fireEvent.click(close); expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('取消跨支線後依 exact-case GET 回讀，刷新四個 owner query 與 context，不抹掉面板完成狀態', async () => {
    const onObserved = vi.fn(); render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} onObserved={onObserved} />);
    fireEvent.click(screen.getByRole('button', { name: /確認服務日期與排班/ }));
    const entry = await screen.findByRole('button', { name: '取消訂單' });
    await waitFor(() => expect(entry).toBeEnabled()); fireEvent.click(entry);
    const input = screen.getByLabelText('受控操作草稿'); fireEvent.change(input, { target: { value: '保留收據' } });
    let resolve!: (value: ReturnType<typeof page>) => void;
    mocks.core.mockImplementationOnce(() => new Promise<ReturnType<typeof page>>((done) => { resolve = done; }));
    mocks.detail.mockResolvedValue({ case_no: CASE, client_name: '測試客戶', client_id: 1, order_status: '訂單取消', identity_status: null, actual_start_date: '2026-09-01' });
    fireEvent.click(screen.getByRole('button', { name: '模擬收據與正式回讀完成' }));
    await waitFor(() => expect(mocks.core).toHaveBeenCalledTimes(2));
    expect(mocks.core).toHaveBeenLastCalledWith({ page_size: 20, lifecycle_scope: 'all', case_no_search: CASE }, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(mocks.detail).toHaveBeenCalledTimes(2); expect(mocks.terms).toHaveBeenCalledTimes(2); expect(mocks.assignment).toHaveBeenCalledTimes(2);
    expect(onObserved).toHaveBeenCalledTimes(1); expect(input).toHaveValue('保留收據');
    expect(screen.getByText('此面板已觀察完成')).toBeInTheDocument();
    expect(screen.getByText('Owner context revision 1')).toBeInTheDocument();
    await act(async () => { resolve(page(true)); });
    expect(screen.queryByRole('button', { name: '重開訂單' })).not.toBeInTheDocument();
    expect(screen.queryByText('正常完工操作入口')).not.toBeInTheDocument();
    expect(screen.getAllByText('訂單取消').length).toBeGreaterThan(0);
    expect(screen.getByLabelText('受控操作草稿')).toBe(input);
    fireEvent.click(screen.getByRole('button', { name: '返回案件處理' }));
    expect(screen.queryByRole('button', { name: '重開訂單' })).not.toBeInTheDocument();
  });

  it('待服務且實際開始日尚未到達時不顯示服務中換人，保留服務前更換月嫂入口', async () => {
    const timeline = page();
    timeline.items[0]!.lifecycle_status = '訂單成立';
    timeline.items[0]!.current_core_stage_code = 'confirmed_service_dates';
    mocks.core.mockResolvedValue(timeline);
    mocks.detail.mockResolvedValue({
      case_no: CASE, client_name: '測試客戶', client_id: 1,
      order_status: '訂單成立', identity_status: null, actual_start_date: '2099-12-17',
    });
    mocks.assignment.mockResolvedValue({
      case_no: CASE,
      service_started: false,
      assignments: [{
        assignment_id: 124, candidate_key: null, staff_id: 7, sequence: 1,
        assigned_start_date: '2099-12-17', assigned_end_date: '2100-01-08',
        official_service_dates: ['2099-12-17'], actual_hours: null, lineage_source_assignment_ids: [],
      }],
    });

    render(<OrderWorkbenchV2Drawer caseNo={CASE} branchType="normal" onClose={vi.fn()} />);

    const replaceBeforeService = await screen.findByRole('button', { name: '服務前更換月嫂 →' });
    expect(replaceBeforeService).toBeVisible();
    const related = within(screen.getByRole('region', { name: '服務安排相關操作' }));
    expect(related.queryByText('服務中換人', { selector: 'summary' })).not.toBeInTheDocument();
    expect(related.queryByRole('link', { name: /服務中換人/ })).not.toBeInTheDocument();
  });
});
