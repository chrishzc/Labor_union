import { act, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { serviceArrangementStatusClient } from '../../../../../../../api/scheduling/service_arrangement_status_client';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { OrderAutomaticCompletionStatus } from '../../../../../../../components/OrderAutomaticCompletionStatus';

vi.mock('../../../../../../../api/scheduling/service_arrangement_status_client', () => ({
  serviceArrangementStatusClient: { completion: vi.fn() },
}));

it('shows that the order is waiting for its first formal schedule', async () => {
  vi.mocked(serviceArrangementStatusClient.completion).mockResolvedValue({
    case_no: 'COMPLETION-QUERY',
    current_status: '訂單成立',
    state: 'awaiting_schedule',
    completion_instant: null,
    blockers: ['auto_complete.effective_generation_missing'],
  });

  render(<OrderAutomaticCompletionStatus caseNo="COMPLETION-QUERY" revision={0} />);

  expect(await screen.findByText('等待正式排班')).toBeInTheDocument();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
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
