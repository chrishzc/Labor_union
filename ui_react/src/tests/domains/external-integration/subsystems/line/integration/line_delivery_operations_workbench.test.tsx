import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { NotificationTasksPage } from '../../../../../../pages/NotificationTasksPreviewPage';
import { notificationTasksClient, type NotificationItem } from '../../../../../../api/line_notifications/notification_tasks_client';
import { lineDeliveryQueryClient } from '../../../../../../api/line_delivery/line_delivery_query_client';
import type { LineDeliveryDetail } from '../../../../../../api/line_delivery/line_delivery_query_schemas';
import { mapLineDeliveryQueryError } from '../../../../../../api/line_delivery/line_delivery_query_errors';
import { LineDeliveryTaskActions } from '../../../../../../components/LineDeliveryTaskActions';
import { ApiHttpError, ApiTimeoutError, type GlobalTypedError } from '../../../../../../api/shared/typed_errors';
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
  expect(screen.getByText('操作已受理。請查看最新通知狀態。').closest('[role=status]')).toHaveClass('ui-feedback-banner--warning');
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith('/api/v1/line/tasks/7/retry', expect.objectContaining({ idempotency_key: expect.any(String) }), expect.anything());
  expect(screen.queryByRole('button', { name: '寄送與異常' })).not.toBeInTheDocument();
});

it.each([
  ['pending','待寄送','warning'], ['processing','寄送中','warning'],
  ['retryable_failed','等待重試','warning'], ['failed','寄送失敗','error'],
  ['cancelled','已取消','status'], ['sent','已送出','success'],
] as const)('寄送狀態 %s 只使用真實讀回對應色調', async (status, label, tone) => {
  vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValue(taskDetail(status));
  render(<LineDeliveryTaskActions id={7} onCommitted={vi.fn()} />);
  expect(await screen.findByText(label)).toHaveClass(`ui-feedback-banner--${tone}`);
  expect(screen.getByText(label)).toHaveAttribute('role','status');
});

it('補送異常通知受理後僅提示待核對，不能顯示成功送達', async () => {
  window.location.hash = '#line-management?tab=delivery&view=failures&issue=' + issueKey;
  vi.spyOn(transport, 'get').mockResolvedValue({ data: {
    case_no: '116000001', notification_reason: 'recipient_unavailable',
    handling: { target_kind: 'notification_failure', target_identity: issueKey, needs_attention: true,
      allowed_actions: ['replay'], blocked_reason: null },
    related_task_ids: [], sources: [{ source_event_id: 11, event_code: 'client.second_payment_due',
      can_replay: true, unavailable_reason: null }],
  } });
  vi.spyOn(transport, 'post').mockResolvedValue({data:{source_event_id:11,replayed_source_event_id:12}});
  render(<NotificationTasksPage />);
  fireEvent.click(await screen.findByRole('button', {name:'補送通知'}));
  expect(await screen.findByText('已受理補送，請核對最新寄送狀態。')).toHaveClass('ui-feedback-banner--warning');
  expect(screen.getByText('已受理補送，請核對最新寄送狀態。')).toHaveAttribute('role','status');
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
  expect(screen.getByText(message)).toHaveClass('ui-feedback-banner--error');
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

function typedRejection(status: number, category: GlobalTypedError['category'], code: string, message: string) {
  return new ApiHttpError(status, code, message, false, undefined, {
    category, code, message, field_errors: [], domain_blockers: [], retryable: false,
    correlation_id: 'request-correlation', current_version: null,
  });
}

it.each([
  [409, 'conflict', 'conflict', '資料版本或目前狀態發生衝突'],
  [422, 'validation', 'request_validation_error', '請求欄位不符合契約'],
  [404, 'not_found', 'resource_not_found', '找不到要求的資源'],
] as const)('重送確定被拒 %s 時先讀回，只有承辦再次操作才使用新鍵', async (status, category, code, message) => {
  const read = vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValue(taskDetail());
  const onCommitted = vi.fn().mockResolvedValue(undefined);
  const post = vi.spyOn(transport, 'post')
    .mockRejectedValueOnce(typedRejection(status, category, code, message))
    .mockResolvedValue({ data: { task_id: 7, status: 'pending' } });
  render(<LineDeliveryTaskActions id={7} onCommitted={onCommitted} />);
  fireEvent.click(await screen.findByRole('button', { name: '重送訊息' }));
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent('本次操作未套用');
  expect(alert).toHaveTextContent(message);
  expect(alert).toHaveTextContent(code);
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  expect(sessionStorage.getItem('line-delivery-retry:7')).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
  expect(onCommitted).not.toHaveBeenCalled();
  fireEvent.click(await screen.findByRole('button', { name: '重送訊息' }));
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  expect(post.mock.calls[1][1]).not.toEqual(post.mock.calls[0][1]);
});

it('確認結清遭寄送中衝突，保留原因但不得用舊識別重放', async () => {
  const pending = taskDetail('pending');
  pending.handling.allowed_actions = ['cancel'];
  const processing = taskDetail('processing');
  processing.handling.allowed_actions = [];
  const read = vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValueOnce(pending).mockResolvedValue(processing);
  const post = vi.spyOn(transport, 'post')
    .mockRejectedValue(typedRejection(409, 'conflict', 'conflict', '資料版本或目前狀態發生衝突'));
  render(<LineDeliveryTaskActions id={7} onCommitted={vi.fn()} />);
  fireEvent.click(await screen.findByRole('button', { name: '不再寄送／結清' }));
  fireEvent.change(screen.getByRole('textbox', { name: '結清原因（選填）' }), {target:{value:'已電話通知'}});
  fireEvent.click(screen.getByRole('button', { name: '確認結清寄送工作' }));
  expect(await screen.findByText('寄送中')).toBeVisible();
  expect(read).toHaveBeenCalledTimes(2);
  expect(sessionStorage.getItem('line-delivery-close:7')).toBeNull();
  expect(screen.queryByRole('button', { name: '核對前次結清結果' })).not.toBeInTheDocument();
  expect(post).toHaveBeenCalledTimes(1);
});

it('重送已受理但摘要讀回失敗時，重新核對只讀取、不重送', async () => {
  const pending = taskDetail('pending');
  pending.handling.allowed_actions = [];
  const read = vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValueOnce(taskDetail()).mockResolvedValue(pending);
  const post = vi.spyOn(transport, 'post').mockResolvedValue({ data: { task_id: 7, status: 'pending' } });
  const onCommitted = vi.fn().mockRejectedValue(new Error('summary reload'));
  render(<LineDeliveryTaskActions id={7} onCommitted={onCommitted} />);
  fireEvent.click(await screen.findByRole('button', { name: '重送訊息' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('操作已受理，但未能更新相關畫面');
  expect(screen.getByText(/已受理重送/)).toHaveClass('ui-feedback-banner--warning');
  expect(await screen.findByText('待寄送')).toBeVisible();
  expect(sessionStorage.getItem('line-delivery-retry:7')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '重新核對寄送工作' }));
  await waitFor(() => expect(read).toHaveBeenCalledTimes(3));
  expect(post).toHaveBeenCalledTimes(1);
});

it.each([408, 429, 503, 'decode'] as const)('重送 %s 的結果未明時保留同鍵跨掛載重試', async (failure) => {
  vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValue(taskDetail());
  const post = vi.spyOn(transport, 'post');
  if (failure === 'decode') post.mockResolvedValueOnce({ data: { task_id: 999, status: 'pending' } });
  else post.mockRejectedValueOnce(new ApiHttpError(failure, 'unavailable', 'unknown', true));
  post.mockResolvedValue({ data: { task_id: 7, status: 'pending' } });
  const onCommitted = vi.fn().mockResolvedValue(undefined);
  const first = render(<LineDeliveryTaskActions id={7} onCommitted={onCommitted} />);
  const retry = () => screen.findByRole('button', { name: '重送訊息' });
  fireEvent.click(await retry());
  expect(await screen.findByRole('alert')).toHaveTextContent('尚未確認操作完成');
  expect(onCommitted).not.toHaveBeenCalled();
  const key = sessionStorage.getItem('line-delivery-retry:7');
  expect(key).toBeTruthy();
  first.unmount();
  render(<LineDeliveryTaskActions id={7} onCommitted={onCommitted} />);
  fireEvent.click(await retry());
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1]);
  expect(post.mock.calls[1][1]).toMatchObject({ idempotency_key: key });
});

it.each([
  [403, 'forbidden', 'permission_denied', '沒有權限核對寄送工作'],
  [404, 'not_found', 'resource_not_found', '找不到要求的資源'],
  [409, 'idempotency_mismatch', 'idempotency_mismatch', '操作識別不符'],
] as const)('逾時後重新開頁遇 %s，不把原操作當成未套用，也不換鍵', async (status, category, code, message) => {
  vi.spyOn(lineDeliveryQueryClient, 'detail').mockResolvedValue(taskDetail());
  const onCommitted = vi.fn().mockResolvedValue(undefined);
  const post = vi.spyOn(transport, 'post')
    .mockRejectedValueOnce(new ApiTimeoutError(1000, '逾時'))
    .mockRejectedValueOnce(typedRejection(status, category, code, message))
    .mockResolvedValue({ data: { task_id: 7, status: 'pending' } });
  const first = render(<LineDeliveryTaskActions id={7} onCommitted={onCommitted} />);
  const retry = () => screen.findByRole('button', { name: '重送訊息' });
  fireEvent.click(await retry());
  expect(await screen.findByRole('alert')).toHaveTextContent('尚未確認操作完成');
  const key = sessionStorage.getItem('line-delivery-retry:7');
  expect(key).toBeTruthy();
  first.unmount();

  render(<LineDeliveryTaskActions id={7} onCommitted={onCommitted} />);
  fireEvent.click(await retry());
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent(message);
  expect(alert).toHaveTextContent('尚未確認操作完成');
  expect(alert).not.toHaveTextContent('本次操作未套用');
  expect(onCommitted).not.toHaveBeenCalled();
  expect(sessionStorage.getItem('line-delivery-retry:7')).toBe(key);
  expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1]);

  fireEvent.click(await retry());
  await waitFor(() => expect(onCommitted).toHaveBeenCalledTimes(1));
  expect(post).toHaveBeenCalledTimes(3);
  expect(post.mock.calls[2][1]).toEqual(post.mock.calls[0][1]);
  expect(sessionStorage.getItem('line-delivery-retry:7')).toBeNull();
});
