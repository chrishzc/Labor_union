import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { NotificationTasksPage } from '../../../../../../pages/NotificationTasksPreviewPage';
import { notificationTasksClient, type NotificationItem } from '../../../../../../api/line_notifications/notification_tasks_client';
import { lineDeliveryQueryClient } from '../../../../../../api/line_delivery/line_delivery_query_client';
import type { LineDeliveryDetail } from '../../../../../../api/line_delivery/line_delivery_query_schemas';
import { mapLineDeliveryQueryError } from '../../../../../../api/line_delivery/line_delivery_query_errors';
import { ApiHttpError } from '../../../../../../api/shared/typed_errors';
import { transport } from '../../../../../../api/shared/transport';
import { sessionClient } from '../../../../../../api/auth/session_client';

const time = '2026-11-02T00:00:00Z';
const issueKey = 'ci_' + '1'.repeat(64);

function taskDetail(status: LineDeliveryDetail['task']['status'] = 'failed'): LineDeliveryDetail {
  return {
    task: {
      id: 7, task_id: 7, task_type: 'finance', source_type: 'finance', status,
      scheduled_at: time, created_at: time, updated_at: time, completed_attempts: 1,
      max_attempts: 3, next_retry_at: status === 'retryable_failed' ? time : null, sent_at: null, failed_at: time,
    },
    attempts: [],
    handling: {
      target_kind: 'delivery_task', target_identity: '7', needs_attention: true,
      allowed_actions: ['retry'], blocked_reason: null,
    },
  };
}

function incoming(patch: Partial<NotificationItem> = {}): NotificationItem {
  return {
    id: 'delivery:7', source: 'delivery', group: 'support', title: '一期款通知寄送失敗',
    case_no: null, reference_id: 7, person: '', summary: 'LINE 通知尚未送出',
    reason: '寄送失敗', time, tag: '待處理', recipient: null, message: null,
    unavailable_reason: null, expected_version: null, delivery_status: 'failed', payment: null, log: null,
    ...patch,
  };
}

beforeEach(() => {
  sessionStorage.clear();
  vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-session');
  vi.spyOn(notificationTasksClient, 'catalog').mockResolvedValue([]);
  vi.spyOn(notificationTasksClient, 'list').mockResolvedValue({ items: [], total: 0, next_cursor: null });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.history.replaceState(null, '', '/');
});

it('通知事項可直接重送確認失敗的工作，重送只回報受理', async () => {
  vi.mocked(notificationTasksClient.catalog).mockResolvedValue([
    { source: 'delivery', group: 'support', label: '寄送失敗', category_id: 'delivery_issues', category_label: '通知寄送異常' },
  ]);
  vi.mocked(notificationTasksClient.list).mockResolvedValue({ items: [incoming()], total: 1, next_cursor: null });
  vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValue(taskDetail());
  const post = vi.spyOn(transport, 'post').mockResolvedValue({ data: { task_id: 7, status: 'pending' } });
  render(<NotificationTasksPage />);
  fireEvent.click(await screen.findByRole('button', { name: '核對與重送' }));
  fireEvent.click(await screen.findByRole('button', { name: '重送訊息' }));
  expect(await screen.findByText('操作已受理。請查看最新通知狀態。')).toBeVisible();
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith('/api/v1/line/tasks/7/retry', expect.objectContaining({ idempotency_key: expect.any(String) }), expect.anything());
  expect(screen.queryByRole('button', { name: '寄送與異常' })).not.toBeInTheDocument();
});

it('重送結果未明時，重新開頁只用原鍵接續', async () => {
  window.location.hash = '#line-management?tab=delivery&task=7';
  vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValue(taskDetail());
  const post = vi.spyOn(transport, 'post')
    .mockRejectedValueOnce(new Error('network'))
    .mockResolvedValue({ data: { task_id: 7, status: 'pending' } });
  const first = render(<NotificationTasksPage />);
  fireEvent.click(await screen.findByRole('button', { name: '重送訊息' }));
  await screen.findByText(/前次|尚未確認操作完成/);
  first.unmount();
  render(<NotificationTasksPage />);
  fireEvent.click(await screen.findByRole('button', { name: '重送訊息' }));
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1]);
});

it('舊寄送連結可查看系統自動重試狀態，且不能再人工重送', async () => {
  window.location.hash = '#line-notifications?tab=delivery&task=7';
  vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValue(taskDetail('retryable_failed'));
  const post = vi.spyOn(transport, 'post');
  render(<NotificationTasksPage />);
  expect(await screen.findByText(/下次自動重試/)).toBeVisible();
  expect(screen.queryByRole('button', { name: '重送訊息' })).not.toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});

it.each([
  [410, 'line_delivery_history_expired', /完整內容與嘗試明細已清除/],
  [409, 'line_delivery_history_expired', /目前無法完成操作/],
])('舊單筆入口讀取失敗 %s 以封閉原因提示且無寄送按鈕', async (status, code, message) => {
  window.location.hash = '#line-notifications?tab=delivery&task=7';
  vi.spyOn(lineDeliveryQueryClient, 'detail')
    .mockRejectedValue(mapLineDeliveryQueryError(new ApiHttpError(status, code, 'private provider diagnostic')));
  const post = vi.spyOn(transport, 'post');
  render(<NotificationTasksPage />);
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryByText('private provider diagnostic')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '重送訊息' })).not.toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});

it('舊通知異常連結核對原通知，待補齊時提供修正入口而非重送', async () => {
  window.location.hash = '#line-management?tab=delivery&view=failures&issue=' + issueKey;
  vi.spyOn(transport, 'get').mockResolvedValue({ data: {
    case_no: '116000001', notification_reason: 'recipient_unavailable',
    handling: { target_kind: 'notification_failure', target_identity: issueKey, needs_attention: true,
      allowed_actions: [], blocked_reason: null },
    related_task_ids: [], sources: [{ source_event_id: 11, event_code: 'client.second_payment_due',
      can_replay: false, unavailable_reason: '案件群組尚不可用。' }],
  } });
  const post = vi.spyOn(transport, 'post');
  render(<NotificationTasksPage />);
  expect(await screen.findByText('案件群組尚不可用。')).toBeVisible();
  expect(screen.getByRole('link', { name: '本案案件群組設定' })).toHaveAttribute('href', expect.stringContaining('116000001'));
  expect(screen.queryByRole('button', { name: '補送通知' })).not.toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});
