import { render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { OrderAssignmentPlanPanel } from '../../../../../../../components/OrderAssignmentPlanPanel';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';

const mocks = vi.hoisted(() => ({
  getAssignmentPlan: vi.fn(),
  queryPlan: vi.fn(),
  queryStaff: vi.fn(),
}));

vi.mock('../../../../../../../api/orders/order_query_client', () => ({
  ordersQueryClient: {
    getAssignmentPlan: mocks.getAssignmentPlan,
  },
}));

vi.mock('../../../../../../../api/staff_directory/staff_directory_client', () => ({
  createStaffDirectoryClient: () => ({ queryPage: mocks.queryStaff }),
}));

vi.mock('../../../../../../../api/scheduling/waiting_deposit_lock_client', () => ({
  waitingDepositLockClient: { queryPlan: mocks.queryPlan },
}));

vi.mock('../../../../../../../components/MatchingScheduleAndAssignmentActions', () => ({
  MatchingScheduleAndAssignmentActions: ({ planId, officialServiceDates }: { planId: number; officialServiceDates: string[] }) => (
    <section aria-label="mock 日期表確認與排班">matching plan {planId}<p>{officialServiceDates.join('、')}</p></section>
  ),
}));

function assignmentPlan() {
  return {
    case_no: 'CASE-ASSIGNMENT-PLAN',
    order_version: 21,
    scheduling_version: 12,
    scheduling_generation: 3,
    client_finance_version: 8,
    payroll_version: 5,
    contracted_service_days: 4,
    service_hours_per_day: 8,
    service_started: false,
    assignments: [
      {
        assignment_id: 301,
        candidate_key: null,
        staff_id: 8891,
        sequence: 1,
        assigned_start_date: '2026-09-10',
        assigned_end_date: '2026-09-11',
        official_service_dates: ['2026-09-10', '2026-09-11'],
        actual_hours: null,
        lineage_source_assignment_ids: [],
      },
      {
        assignment_id: 302,
        candidate_key: null,
        staff_id: 8892,
        sequence: 2,
        assigned_start_date: '2026-09-12',
        assigned_end_date: '2026-09-13',
        official_service_dates: ['2026-09-12', '2026-09-13'],
        actual_hours: null,
        lineage_source_assignment_ids: [301],
      },
    ],
  };
}

describe('正式指派自動回讀與排班明細', () => {
  beforeEach(() => {
    mocks.getAssignmentPlan.mockReset();
    mocks.queryPlan.mockReset();
    mocks.queryStaff.mockReset();
    mocks.queryStaff.mockImplementation(async ({ staffId }: { staffId: number }) => ({
      items: [{ id: staffId, union_no: staffId === 8891 ? 'A010' : 'A002', name: '同名月嫂', phone: null, education: null }], next_cursor: null,
    }));
    mocks.queryPlan.mockResolvedValue({
      planId: 51, status: 'accepted', activeLockId: 61, planVersion: 4,
      segments: [{ segmentId: 71, sequence: 1, staffId: 8891, assignedStartDate: '2026-09-10', assignedEndDate: '2026-09-13' }],
    });
  });

  it('無有效媒合方案時仍顯示正式指派回讀，而不是資源錯誤', async () => {
    mocks.getAssignmentPlan.mockResolvedValue(assignmentPlan());
    mocks.queryPlan.mockRejectedValue(new ApiHttpError(404, 'resource_not_found', '找不到要求的資源'));
    render(<OrderAssignmentPlanPanel caseNo="CASE-ASSIGNMENT-PLAN" />);
    expect(await screen.findByText(/尚無有效媒合方案/)).toBeInTheDocument();
    expect(screen.queryByText('查看目前月嫂與排班明細')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByLabelText('mock 日期表確認與排班')).toHaveTextContent('matching plan 0');
    expect(screen.getByLabelText('mock 日期表確認與排班')).toHaveTextContent('2026-09-10、2026-09-11、2026-09-12、2026-09-13');
  });

  it('歷史重啟的正式排班直接顯示已沿用原月嫂', async () => {
    const plan = assignmentPlan();
    mocks.getAssignmentPlan.mockResolvedValue({ ...plan, assignments: plan.assignments.slice(0, 1) });
    mocks.queryPlan.mockRejectedValue(new ApiHttpError(404, 'resource_not_found', '找不到要求的資源'));
    render(<OrderAssignmentPlanPanel caseNo="CASE-ASSIGNMENT-PLAN" historicalBinding />);

    expect(await screen.findByText('已沿用原月嫂建立正式排班。')).toBeVisible();
    expect(screen.queryByText(/尚無有效媒合方案/)).not.toBeInTheDocument();
  });

  it('只使用既有 assignment-plan owner facts 顯示正式指派段與官方服務日', async () => {
    mocks.getAssignmentPlan.mockResolvedValue(assignmentPlan());

    render(<OrderAssignmentPlanPanel caseNo="CASE-ASSIGNMENT-PLAN" />);
    await waitFor(() => expect(mocks.getAssignmentPlan).toHaveBeenCalledWith('CASE-ASSIGNMENT-PLAN'));
    expect(screen.queryByText('查看目前月嫂與排班明細')).not.toBeInTheDocument();
    expect(await screen.findByLabelText('mock 日期表確認與排班')).toHaveTextContent('matching plan 51');
    expect(screen.getByLabelText('mock 日期表確認與排班')).toHaveTextContent('2026-09-10、2026-09-11、2026-09-12、2026-09-13');
    await waitFor(() => {
      expect(mocks.queryStaff).toHaveBeenCalledWith({ staffId: 8891 }, expect.objectContaining({ signal: expect.any(AbortSignal) }));
      expect(mocks.queryStaff).toHaveBeenCalledWith({ staffId: 8892 }, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    });
  });
});
