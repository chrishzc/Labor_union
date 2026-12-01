import { act, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { serviceArrangementStatusClient } from '../../../../../../../api/scheduling/service_arrangement_status_client';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { OrderAutomaticCompletionStatus } from '../../../../../../../components/OrderAutomaticCompletionStatus';

vi.mock('../../../../../../../api/scheduling/service_arrangement_status_client', () => ({
  serviceArrangementStatusClient: { completion: vi.fn(), syncCompletionDate: vi.fn() },
}));

it('shows that the order is waiting for its first formal schedule', async () => {
  vi.mocked(serviceArrangementStatusClient.completion).mockResolvedValue({
    case_no: 'COMPLETION-QUERY',
    current_status: '訂單成立',
    state: 'awaiting_schedule',
    completion_instant: null,
    blockers: ['auto_complete.effective_generation_missing'],
    completion_date_sync_available: false,
    current_actual_end_date: null,
    formal_last_service_date: null,
    expected_order_version: 1,
    completion_date_sync_fingerprint: null,
  });

  render(<OrderAutomaticCompletionStatus caseNo="COMPLETION-QUERY" revision={0} />);

  expect(await screen.findByText('等待正式排班')).toBeInTheDocument();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});

it('previews completion date sync and writes nothing when cancelled', async () => {
  vi.mocked(serviceArrangementStatusClient.completion).mockResolvedValue({
    case_no: 'COMPLETION-QUERY',
    current_status: '服務中',
    state: 'blocked',
    completion_instant: '2026-12-04T17:00:00+08:00',
    blockers: ['auto_complete.actual_end_date_drift'],
    completion_date_sync_available: true,
    current_actual_end_date: '2026-12-04',
    formal_last_service_date: '2026-11-26',
    expected_order_version: 3,
    completion_date_sync_fingerprint: 'a'.repeat(64),
  });

  render(<OrderAutomaticCompletionStatus caseNo="COMPLETION-QUERY" revision={0} />);

  (await screen.findByRole('button', { name: '同步完工日期' })).click();
  expect(await screen.findByText(/2026-12-04.*2026-11-26/)).toBeInTheDocument();
  screen.getByRole('button', { name: '取消' }).click();
  expect(serviceArrangementStatusClient.syncCompletionDate).not.toHaveBeenCalled();
});

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

it('identifies invalid completion facts as needing review and stops polling', async () => {
  vi.useFakeTimers();
  vi.mocked(serviceArrangementStatusClient.completion).mockRejectedValue(
    new ApiHttpError(409, 'auto_completion_authoritative_facts_invalid', '服務完成資料尚未齊備或不一致。'),
  );

  render(<OrderAutomaticCompletionStatus caseNo="COMPLETION-QUERY" revision={0} />);

  await act(async () => {
    await Promise.resolve();
  });
  expect(screen.getByRole('alert')).toHaveTextContent('服務完成資料需核對');
  expect(screen.queryByText('等待正式排班')).not.toBeInTheDocument();
  expect(serviceArrangementStatusClient.completion).toHaveBeenCalledTimes(1);

  await act(async () => {
    await vi.advanceTimersByTimeAsync(25000);
  });
  expect(serviceArrangementStatusClient.completion).toHaveBeenCalledTimes(1);
});
