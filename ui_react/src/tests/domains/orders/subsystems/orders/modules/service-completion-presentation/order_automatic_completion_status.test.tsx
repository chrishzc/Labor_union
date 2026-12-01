import { act, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { serviceArrangementStatusClient } from '../../../../../../../api/scheduling/service_arrangement_status_client';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { OrderAutomaticCompletionStatus } from '../../../../../../../components/OrderAutomaticCompletionStatus';

vi.mock('../../../../../../../api/scheduling/service_arrangement_status_client', () => ({
  serviceArrangementStatusClient: { completion: vi.fn(), syncCompletionDate: vi.fn() },
}));

const sessionMock = vi.hoisted(() => ({ capabilities: ['line.matching.override'] as string[] }));
vi.mock('../../../../../../../api/auth/session_client', () => ({
  sessionClient: { getUser: () => ({ capabilities: sessionMock.capabilities }) },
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

it('pins the preview snapshot and rejects confirm after polling changes it', async () => {
  vi.useFakeTimers();
  const first = {
    case_no: 'COMPLETION-QUERY', current_status: '服務中', state: 'blocked' as const,
    completion_instant: '2026-12-04T17:00:00+08:00', blockers: ['auto_complete.actual_end_date_drift'],
    completion_date_sync_available: true, current_actual_end_date: '2026-12-04',
    formal_last_service_date: '2026-11-26', expected_order_version: 3,
    completion_date_sync_fingerprint: 'a'.repeat(64),
  };
  vi.mocked(serviceArrangementStatusClient.completion)
    .mockResolvedValueOnce(first)
    .mockResolvedValue({ ...first, formal_last_service_date: '2026-11-29', expected_order_version: 4, completion_date_sync_fingerprint: 'b'.repeat(64) });

  render(<OrderAutomaticCompletionStatus caseNo="COMPLETION-QUERY" revision={0} />);
  await act(async () => { await Promise.resolve(); });
  screen.getByRole('button', { name: '同步完工日期' }).click();
  await act(async () => { await Promise.resolve(); });
  expect(screen.getByText(/訂單結束日將由/)).toHaveTextContent('2026-11-26');
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(screen.getByText(/訂單結束日將由/)).toHaveTextContent('2026-11-26');
  expect(screen.getByRole('button', { name: '確認同步' })).toBeDisabled();
  expect(screen.getByRole('alert')).toHaveTextContent('重新開啟預覽');
  expect(serviceArrangementStatusClient.syncCompletionDate).not.toHaveBeenCalled();
});

it('hides sync from read-only staff without scheduling edit capability', async () => {
  sessionMock.capabilities = ['line.matching.read'];
  vi.mocked(serviceArrangementStatusClient.completion).mockResolvedValue({
    case_no: 'COMPLETION-QUERY', current_status: '服務中', state: 'blocked',
    completion_instant: '2026-12-04T17:00:00+08:00', blockers: ['auto_complete.actual_end_date_drift'],
    completion_date_sync_available: true, current_actual_end_date: '2026-12-04',
    formal_last_service_date: '2026-11-26', expected_order_version: 3,
    completion_date_sync_fingerprint: 'a'.repeat(64),
  });
  render(<OrderAutomaticCompletionStatus caseNo="COMPLETION-QUERY" revision={0} />);
  expect(await screen.findByText('自動完工受阻')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '同步完工日期' })).not.toBeInTheDocument();
  sessionMock.capabilities = ['line.matching.override'];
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
