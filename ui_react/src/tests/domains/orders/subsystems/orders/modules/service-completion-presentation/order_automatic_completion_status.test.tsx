import { act, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { orderServiceCompletionClient } from '../../../../../../../api/orders/order_service_completion_client';
import { serviceArrangementStatusClient } from '../../../../../../../api/scheduling/service_arrangement_status_client';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { OrderAutomaticCompletionStatus } from '../../../../../../../components/OrderAutomaticCompletionStatus';

vi.mock('../../../../../../../api/orders/order_service_completion_client', () => ({
  orderServiceCompletionClient: { preview: vi.fn(), apply: vi.fn() },
}));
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
    background_job_failed: false,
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
    background_job_failed: false,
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
    background_job_failed: false,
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
    background_job_failed: false,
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

it('surfaces background job failure when due and allows manual completion via preview and apply', async () => {
  const onObserved = vi.fn();
  vi.mocked(serviceArrangementStatusClient.completion).mockResolvedValue({
    case_no: 'COMPLETION-QUERY', current_status: '服務中', state: 'due',
    completion_instant: '2026-11-30T23:59:59.999999+08:00', blockers: [],
    completion_date_sync_available: false, current_actual_end_date: '2026-11-30',
    formal_last_service_date: '2026-11-30', expected_order_version: 8,
    completion_date_sync_fingerprint: null, background_job_failed: true,
  });
  const preview = {
    case_no: 'COMPLETION-QUERY', expected_order_version: 8, resulting_order_version: 9,
    current_status: '服務中', completion_instant: '2026-11-30T23:59:59.999999+08:00',
    evaluation_at: '2026-12-03T12:00:00+08:00', official_service_dates: ['2026-11-30'],
    fingerprint: 'c'.repeat(64),
  };
  vi.mocked(orderServiceCompletionClient.preview).mockResolvedValue(preview);
  vi.mocked(orderServiceCompletionClient.apply).mockResolvedValue({
    case_no: 'COMPLETION-QUERY', idempotency_key: 'ui-key', order_version: 9,
    lifecycle_event_id: 101, completion_instant: preview.completion_instant,
    evaluation_at: preview.evaluation_at, command_fingerprint: 'd'.repeat(64),
  });

  render(<OrderAutomaticCompletionStatus caseNo="COMPLETION-QUERY" revision={0} onObserved={onObserved} />);

  expect(await screen.findByRole('alert')).toHaveTextContent('自動完工背景工作執行失敗');
  await act(async () => {
    screen.getByRole('button', { name: '手動確認完工' }).click();
    await Promise.resolve();
  });
  expect(orderServiceCompletionClient.preview).toHaveBeenCalledWith('COMPLETION-QUERY');
  expect(await screen.findByText(/預計版本：9/)).toBeInTheDocument();

  await act(async () => {
    screen.getByRole('button', { name: '確認手動完工' }).click();
    await Promise.resolve();
  });
  expect(orderServiceCompletionClient.apply).toHaveBeenCalledWith(
    'COMPLETION-QUERY',
    preview,
    '手動推進服務完成',
    expect.stringMatching(/^ui-order-service-completion-/),
  );
  expect(onObserved).toHaveBeenCalledTimes(1);
});
