/**
 * File: order_service_completion_actions.test.tsx
 * Description: 驗證 Orders 服務完成的business-first Preview／Confirm／Apply與closed error。
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiHttpError } from '../api/shared/typed_errors';
import { orderServiceCompletionClient } from '../api/orders/order_service_completion_client';
import { orderMutationFlowStore } from '../adapters/orders/order_mutation_flow_store';
import { OrderServiceCompletionActions } from '../components/OrderServiceCompletionActions';

const readback = vi.hoisted(() => ({ detail: vi.fn(), terms: vi.fn() }));
vi.mock('../api/orders/order_query_client', () => ({
  ordersQueryClient: { getOrderDetail: readback.detail, getOrderTerms: readback.terms },
}));

vi.mock('../api/orders/order_service_completion_client', () => ({
  orderServiceCompletionClient: { preview: vi.fn(), apply: vi.fn() },
}));

const preview = {
  case_no: '115000001',
  expected_order_version: 4,
  resulting_order_version: 5,
  current_status: '服務中',
  completion_instant: '2026-08-31T10:00:00+08:00',
  evaluation_at: '2026-08-31T10:00:00+08:00',
  official_service_dates: ['2026-08-30', '2026-08-31'],
  fingerprint: 'a'.repeat(64),
};

const receipt = {
  case_no: '115000001',
  idempotency_key: 'completion-key',
  order_version: 5,
  lifecycle_event_id: 77,
  completion_instant: preview.completion_instant,
  evaluation_at: preview.evaluation_at,
  command_fingerprint: 'b'.repeat(64),
};

describe('OrderServiceCompletionActions', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    orderMutationFlowStore.clearAll();
    readback.detail.mockImplementation(async (caseNo: string) => ({ case_no: caseNo, order_status: '訂單完成' }));
    readback.terms.mockImplementation(async (caseNo: string) => ({ case_no: caseNo, order_version: 5 }));
    vi.mocked(orderServiceCompletionClient.preview).mockResolvedValue(preview);
    vi.mocked(orderServiceCompletionClient.apply).mockResolvedValue(receipt);
  });

  it('keeps non-service cases read-only with business guidance', () => {
    render(<OrderServiceCompletionActions caseNo="115000001" orderStatus="訂單完成" onCompleted={vi.fn()} />);
    expect(screen.getByRole('status')).toHaveClass('ui-feedback-banner--success');
    expect(screen.getByText(/客戶帳務與服務人員款項流程/)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/Client Finance|Staff Payables|owner|lifecycle controls/i);
    expect(orderServiceCompletionClient.preview).not.toHaveBeenCalled();
  });

  it('keeps pre-service guidance a warning with status semantics', () => {
    render(<OrderServiceCompletionActions caseNo="CASE-001" orderStatus="訂單成立" onCompleted={vi.fn()} />);
    expect(screen.getByRole('status')).toHaveClass('ui-feedback-banner--warning');
    expect(screen.getByRole('status')).toHaveTextContent('只有已確認實際開工');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('checks the current version before a single save and verifies completion readback', async () => {
    const onCompleted = vi.fn();
    render(<OrderServiceCompletionActions caseNo="115000001" orderStatus="服務中" onCompleted={onCompleted} />);
    expect(screen.getByText(/重新核對排班、完整服務日、服務結束時刻與可完成條件/)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/lifecycle controls|fingerprint|idempotency|receipt/i);

    expect(orderServiceCompletionClient.apply).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('完工原因（選填）'), { target: { value: '已核對最後服務日' } });
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '儲存服務完成' }));

    expect(await screen.findByText('服務完成已登記並完成回讀。')).toHaveClass('ui-feedback-banner--success');
    expect(screen.queryByRole('button', { name: '確認套用服務完成' })).not.toBeInTheDocument();
    expect(orderServiceCompletionClient.apply).toHaveBeenCalledWith('115000001', preview, '已核對最後服務日', expect.any(String));
    await waitFor(() => expect(onCompleted).toHaveBeenCalledOnce());
  });

  it('does not claim successful readback or retain Apply when parent refresh fails', async () => {
    render(<OrderServiceCompletionActions caseNo="CASE-001" orderStatus="服務中" onCompleted={async () => { throw new Error('refresh failed'); }} />);
    expect(orderServiceCompletionClient.apply).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('完工原因（選填）'), { target: { value: '已核對服務日' } });
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '儲存服務完成' }));
    expect(await screen.findByText(/案件狀態尚未回讀確認/)).toBeInTheDocument();
    expect(screen.queryByText('服務完成已登記並完成回讀。')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '確認套用服務完成' })).not.toBeInTheDocument();
  });

  it('fails closed without exposing provider error details', async () => {
    vi.mocked(orderServiceCompletionClient.preview).mockRejectedValueOnce(
      new ApiHttpError(500, 'orders_backend_failed', 'raw SQL connection failed', true),
    );
    render(<OrderServiceCompletionActions caseNo="CASE-001" orderStatus="服務中" onCompleted={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: '儲存服務完成' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('服務完成處理暫時無法使用');
    expect(screen.getByRole('alert')).toHaveClass('ui-feedback-banner--error');
    expect(screen.getByRole('alert')).not.toHaveTextContent(/orders_backend_failed|raw SQL/i);
  });
});
