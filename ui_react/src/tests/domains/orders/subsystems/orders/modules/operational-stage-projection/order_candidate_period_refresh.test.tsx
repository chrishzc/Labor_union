import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { OrderCandidateQueryPanel } from '../../../../../../../components/OrderCandidateQueryPanel';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';

const mocks = vi.hoisted(() => ({ search: vi.fn(), pool: vi.fn(), add: vi.fn() }));
vi.mock('../../../../../../../api/scheduling/matching_candidate_workflow_client', async (importOriginal) => ({ ...await importOriginal<typeof import('../../../../../../../api/scheduling/matching_candidate_workflow_client')>(), matchingCandidateWorkflowClient: { searchInquiryCandidates: mocks.search } }));
vi.mock('../../../../../../../api/scheduling/candidate_contact_pool_client', () => ({
  candidateContactPoolClient: { query: mocks.pool, addCandidates: mocks.add },
  createCandidateAddCommand: (caseNo: string, candidates: unknown[]) => ({ caseNo, candidates, actor: 'operator', eventKey: 'refresh-period' }),
}));

it('offers an explicit period update for an existing candidate and verifies the new period readback', async () => {
  orderMutationFlowStore.clearAll();
  const candidate = { id: 2, staff_id: 2, staff_name: '測試月嫂', status: 'active', willingness: 'willing', service_start_date: '2026-11-15', service_end_date: '2026-12-04' };
  const updated = { ...candidate, service_end_date: '2026-12-11', willingness: 'pending' };
  const pool = { case_no: 'TEST', pool_id: 1, candidates: [candidate] };
  mocks.pool.mockResolvedValueOnce(pool).mockResolvedValue({ ...pool, candidates: [updated] });
  mocks.add.mockResolvedValue({ pool_id: 1, candidate_ids: [2], status: 'recorded' });
  mocks.search.mockResolvedValue({ case_no: 'TEST', planned_start_date: '2026-11-15', planned_end_date: '2026-12-11', conflicts: [], candidate_options: [{ staff_id: 2, staff_name: candidate.staff_name, matching_conditions: { region: { status: 'pending', required_value: null, staff_values: [] }, preferred_service_days: { status: 'pending', required_value: null, staff_values: [] } }, segment_index: 0, case_period_start: '2026-11-15', case_period_end: '2026-12-11', selected_segment_start: '2026-11-15', selected_segment_end: '2026-12-11', full_case_coverage: true, supported_day_count: 27, required_day_count: 27 }] });
  render(<OrderCandidateQueryPanel caseNo="TEST" presentation="workbench" includeMultiCaregiver={false} />);
  await waitFor(() => expect(mocks.search).toHaveBeenCalled());
  const update = await screen.findByRole('button', { name: '更新詢問期間（測試月嫂）' });
  expect(screen.getByText(/更新後須重新記錄接案意願/)).toBeInTheDocument();
  fireEvent.click(update);
  await waitFor(() => expect(mocks.add).toHaveBeenCalledWith(expect.objectContaining({ candidates: [{ staff_id: 2, start_date: '2026-11-15', end_date: '2026-12-11' }] })));
  expect(await screen.findByRole('button', { name: '已加入候選池（測試月嫂）' })).toBeDisabled();
});

it('shows independent advisory dates and keeps the candidate eligible', async () => {
  orderMutationFlowStore.clearAll();
  mocks.pool.mockReset().mockResolvedValue({ case_no: 'CONFLICT', pool_id: 1, candidates: [] });
  mocks.search.mockResolvedValue({ case_no: 'CONFLICT', planned_start_date: '2026-11-15', planned_end_date: '2026-12-05',
    conflicts: [
      { segment_index: 0, staff_id: 1, work_date: '2026-11-15', reason_code: 'active_lock', case_no: null },
      { segment_index: 0, staff_id: 1, work_date: '2026-12-01', reason_code: 'buffer' },
    ], candidate_options: [{ segment_index: 0, staff_id: 1, staff_name: '檔期提醒測試月嫂', matching_conditions: { region: { status: 'pending', required_value: null, staff_values: [] }, preferred_service_days: { status: 'pending', required_value: null, staff_values: [] } }, full_case_coverage: true,
      supported_day_count: 21, required_day_count: 21 }] });
  render(<OrderCandidateQueryPanel caseNo="CONFLICT" presentation="workbench" includeMultiCaregiver={false} />);
  await waitFor(() => expect(mocks.search).toHaveBeenCalled());
  const advisoryGroup = within(await screen.findByRole('region', { name: '有日期警示' }));
  expect(advisoryGroup.getByText('未設定 檔期提醒測試月嫂')).toBeVisible();
  const reminders = advisoryGroup.getByRole('region', { name: '黃色警示日期' });
  expect(reminders).toHaveTextContent('待收訂金鎖定 2026-11-15（共 1 天）');
  expect(reminders).toHaveTextContent('緩衝期 2026-12-01（共 1 天）');
  expect(advisoryGroup.queryByText(/空閒/)).not.toBeInTheDocument();
  expect(advisoryGroup.getByRole('button', { name: '加入候選池（檔期提醒測試月嫂）' })).toBeEnabled();
});

it('shows shortened saved service period and updates stale synthetic inquiry period without auto-sending', async () => {
  orderMutationFlowStore.clearAll();
  mocks.pool.mockReset();
  mocks.search.mockReset();
  mocks.add.mockReset();
  const candidate = {
    id: 3,
    staff_id: 7,
    staff_name: '合成測試月嫂',
    status: 'active',
    willingness: 'willing',
    service_start_date: '2026-12-30',
    service_end_date: '2027-01-15',
  };
  const updated = { ...candidate, service_end_date: '2027-01-08', willingness: 'pending' };
  const pool = { case_no: 'SYNTHETIC-614', pool_id: 1, candidates: [candidate] };
  mocks.pool.mockResolvedValueOnce(pool).mockResolvedValue({ ...pool, candidates: [updated] });
  mocks.add.mockResolvedValue({ pool_id: 1, candidate_ids: [3], status: 'recorded' });
  mocks.search.mockResolvedValue({
    case_no: 'SYNTHETIC-614',
    planned_start_date: '2026-12-30',
    planned_end_date: '2027-01-08',
    conflicts: [],
    candidate_options: [{
      staff_id: 7,
      staff_name: candidate.staff_name,
      matching_conditions: {
        region: { status: 'pending', required_value: null, staff_values: [] },
        preferred_service_days: { status: 'pending', required_value: null, staff_values: [] },
      },
      segment_index: 0,
      case_period_start: '2026-12-30',
      case_period_end: '2027-01-08',
      selected_segment_start: '2026-12-30',
      selected_segment_end: '2027-01-08',
      full_case_coverage: true,
      supported_day_count: 10,
      required_day_count: 10,
    }],
  });

  render(<OrderCandidateQueryPanel caseNo="SYNTHETIC-614" presentation="workbench" includeMultiCaregiver={false} />);
  await waitFor(() => expect(mocks.search).toHaveBeenCalled());

  expect(await screen.findByText('服務期間：2026-12-30 ～ 2027-01-08')).toBeVisible();
  expect(screen.queryByText(/2027-01-15/)).not.toBeInTheDocument();
  expect(mocks.add).not.toHaveBeenCalled();

  const update = await screen.findByRole('button', { name: '更新詢問期間（合成測試月嫂）' });
  expect(screen.getByText(/原詢問期間與本次不同；更新後須重新記錄接案意願/)).toBeInTheDocument();

  fireEvent.click(update);
  await waitFor(() => expect(mocks.add).toHaveBeenCalledWith(expect.objectContaining({
    candidates: [{ staff_id: 7, start_date: '2026-12-30', end_date: '2027-01-08' }],
  })));
  expect(await screen.findByRole('button', { name: '已加入候選池（合成測試月嫂）' })).toBeDisabled();
});
